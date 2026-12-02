"""Board close must authorize the board belonging to the callback message."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationHandlerStop, MessageHandler, filters

from app.handlers import board_handler, inline, messages
from app.handlers.board_handler import handle_board_close_callback
from app.i18n import t
from app.repos import boards_repo
from app.utils.background_tasks import TaskManager
from app.utils.text_format import fits_telegram_html


@pytest.fixture
def close_input(monkeypatch):
    board = {"id": 11, "creator_id": 101, "topic": "Ideas", "entries": [], "last_summary": ""}
    lookup = AsyncMock(return_value=board)
    close = AsyncMock(return_value=True)
    monkeypatch.setattr("app.repos.boards_repo.get_board_by_inline_msg", lookup)
    monkeypatch.setattr("app.repos.boards_repo.close_board", close)
    query = SimpleNamespace(
        data="board_close:11", inline_message_id="inline-A", from_user=SimpleNamespace(id=101), answer=AsyncMock()
    )
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    return SimpleNamespace(
        query=query,
        board=board,
        lookup=lookup,
        close=close,
        bot=bot,
        update=SimpleNamespace(callback_query=query),
        context=SimpleNamespace(bot=bot),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["foreign_payload", "missing_actor", "missing_creator", "foreign_actor", "stale"])
async def test_close_rejects_unbound_or_unauthorized_board(close_input, invalid):
    case = close_input
    if invalid == "foreign_payload":
        case.query.data = "board_close:22"
    elif invalid == "missing_actor":
        case.query.from_user = None
    elif invalid == "missing_creator":
        case.board["creator_id"] = None
    elif invalid == "foreign_actor":
        case.query.from_user.id = 202
    else:
        case.lookup.return_value = None

    await handle_board_close_callback(case.update, case.context)

    case.lookup.assert_awaited_once_with("inline-A")
    case.close.assert_not_awaited()
    case.bot.edit_message_text.assert_not_awaited()
    assert any(call.kwargs.get("show_alert") for call in case.query.answer.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["board_close", "board_close:nope", "board_close:0", "board_close:-1", "other:11"])
async def test_close_rejects_malformed_payload_without_repository_call(close_input, payload):
    close_input.query.data = payload
    await handle_board_close_callback(close_input.update, close_input.context)
    close_input.lookup.assert_not_awaited()
    close_input.close.assert_not_awaited()
    close_input.bot.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_creator_closes_exact_message_board(close_input):
    await handle_board_close_callback(close_input.update, close_input.context)
    close_input.close.assert_awaited_once_with(11)
    edit = close_input.bot.edit_message_text.await_args.kwargs
    assert edit["inline_message_id"] == "inline-A"
    assert "закрыта" in edit["text"]
    assert edit["reply_markup"].inline_keyboard[0][0].callback_data == "inline_noop"


@pytest.mark.asyncio
async def test_failed_close_does_not_publish_closed_ui(close_input):
    close_input.close.return_value = False
    await handle_board_close_callback(close_input.update, close_input.context)
    close_input.close.assert_awaited_once_with(11)
    close_input.bot.edit_message_text.assert_not_awaited()
    assert any(call.kwargs.get("show_alert") for call in close_input.query.answer.await_args_list)


@pytest.fixture
async def inline_board(monkeypatch):
    bot = SimpleNamespace(
        id=914,
        edit_message_reply_markup=AsyncMock(),
        edit_message_text=AsyncMock(),
        answer_callback_query=AsyncMock(),
        send_message=AsyncMock(),
    )
    board = {"id": 11, "creator_id": 101, "inline_msg_id": "inline-A", "topic": "Ideas"}
    lookup = AsyncMock(return_value=board)
    bind = AsyncMock(return_value=board)
    append = AsyncMock(return_value=[{"user": "Member", "text": "An idea"}])
    task_manager = TaskManager()
    monkeypatch.setattr(boards_repo, "create_board", AsyncMock(return_value=11))
    monkeypatch.setattr(boards_repo, "get_board_by_inline_msg", lookup)
    monkeypatch.setattr(boards_repo, "get_board_by_chat_msg", AsyncMock(return_value=None))
    monkeypatch.setattr(boards_repo, "bind_board_reply", bind)
    monkeypatch.setattr(boards_repo, "add_entry", append)
    monkeypatch.setattr(boards_repo, "get_new_entries_count", AsyncMock(return_value=1))
    monkeypatch.setattr(board_handler, "_maybe_synthesize", AsyncMock())
    monkeypatch.setattr(board_handler, "check_user_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(board_handler, "try_submit_task", task_manager.try_submit)
    yield SimpleNamespace(
        bot=bot,
        board=board,
        bind=bind,
        append=append,
        task_manager=task_manager,
        context=SimpleNamespace(bot=bot),
    )
    await task_manager.drain()


def _telegram_user(user_id, first_name="Member", *, is_bot=False):
    return {"id": user_id, "first_name": first_name, "is_bot": is_bot}


def _reply_update(case, markup, *, edited=False, command=False, **reply_changes):
    chat = {"id": -10012, "type": "supergroup", "title": "Ideas"}
    original = {
        "message_id": 42,
        "date": 1780000000,
        "chat": chat,
        "from": _telegram_user(101, "Creator"),
        "via_bot": _telegram_user(case.bot.id, is_bot=True),
        "text": "Ideas",
        "reply_markup": markup,
        **reply_changes,
    }
    return Update.de_json(
        {
            "update_id": 1,
            "edited_message" if edited else "message": {
                "message_id": 43,
                "date": 1780000001,
                "chat": chat,
                "from": _telegram_user(202),
                "text": "/help" if command else "An idea",
                "entities": [{"type": "bot_command", "offset": 0, "length": 5}] if command else [],
                "reply_to_message": original,
            },
        },
        case.bot,
    )


def _chosen_update(case):
    return Update.de_json(
        {
            "update_id": 1,
            "chosen_inline_result": {
                "result_id": "board",
                "from": _telegram_user(101),
                "query": "board: Ideas",
                "inline_message_id": "inline-A",
            },
        },
        case.bot,
    )


@pytest.mark.asyncio
async def test_chosen_inline_board_collects_first_reply_without_button_press(inline_board):
    case = inline_board
    await inline.handle_chosen_inline_result(_chosen_update(case), case.context)
    edit = case.bot.edit_message_reply_markup.await_args.kwargs
    assert edit["inline_message_id"] == "inline-A"
    assert await board_handler.try_handle_board_reply(_reply_update(case, edit["reply_markup"].to_dict()), case.context)

    case.bind.assert_awaited_once_with(board_id=11, creator_id=101, chat_id=-10012, message_id=42)
    case.append.assert_awaited_once_with(board_id=11, user_name="Member", text="An idea", message_id=43)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_creator", [True, False])
async def test_unavailable_creator_closes_card_and_transient_failure_keeps_it_recoverable(
    inline_board, missing_creator
):
    case = inline_board
    boards_repo.create_board.return_value = None
    boards_repo.get_board_by_inline_msg.return_value = None
    if missing_creator:
        boards_repo.create_board.side_effect = boards_repo.BoardCreatorUnavailable

    await inline.handle_chosen_inline_result(_chosen_update(case), case.context)

    case.bot.edit_message_reply_markup.assert_not_awaited()
    if missing_creator:
        edit = case.bot.edit_message_text.await_args.kwargs
        assert edit["inline_message_id"] == "inline-A"
        assert "проверить доступ" in edit["text"]
        assert edit["reply_markup"] == board_handler._closed_keyboard()
    else:
        case.bot.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_inline_only_callback_recovers_legacy_pending_board(inline_board, expired):
    case = inline_board
    if expired:
        case.bot.answer_callback_query.side_effect = BadRequest("Query is too old")
    update = Update.de_json(
        {
            "update_id": 2,
            "callback_query": {
                "id": "pending",
                "from": _telegram_user(202),
                "chat_instance": "some-chat",
                "inline_message_id": "inline-A",
                "data": "board_link:pending",
            },
        },
        case.bot,
    )
    assert update.callback_query.message is None
    await board_handler.handle_board_link_callback(update, case.context)
    edit = case.bot.edit_message_reply_markup.await_args.kwargs
    assert edit["inline_message_id"] == "inline-A"
    assert edit["reply_markup"].inline_keyboard[0][0].callback_data == "board_refresh:11"
    case.bind.assert_not_awaited()
    assert "повторите" in case.bot.answer_callback_query.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_pending_click_during_initialization_explains_how_to_retry(inline_board):
    case = inline_board
    boards_repo.get_board_by_inline_msg.return_value = None
    update = Update.de_json(
        {
            "update_id": 3,
            "callback_query": {
                "id": "early",
                "from": _telegram_user(101),
                "chat_instance": "some-chat",
                "inline_message_id": "inline-A",
                "data": "board_link:pending",
            },
        },
        case.bot,
    )

    await board_handler.handle_board_link_callback(update, case.context)
    callback = case.bot.answer_callback_query.await_args.kwargs
    assert callback["show_alert"] and "кнопка «Обновить»" in callback["text"]
    assert "Повторите ответ" in callback["text"] and "создайте новую доску" in callback["text"]
    case.bot.edit_message_reply_markup.assert_not_awaited()
    case.bind.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "forged_pending",
        "other_noop",
        "no_markup",
        "copied_text",
        "forwarded",
        "wrong_chat",
        "mixed_board_ids",
        "foreign_origin",
    ],
)
async def test_reply_never_claims_an_unverified_card(inline_board, variant):
    case = inline_board
    markup = board_handler._active_keyboard(11).to_dict()
    changes = {}
    if variant == "forged_pending":
        markup = {"inline_keyboard": [[{"text": "pending", "callback_data": "board_link:pending"}]]}
    elif variant == "other_noop":
        markup = {"inline_keyboard": [[{"text": "other", "callback_data": "inline_noop"}]]}
    elif variant == "no_markup":
        markup = None
    elif variant == "copied_text":
        changes["via_bot"] = None
    elif variant == "forwarded":
        changes["forward_origin"] = {"type": "user", "date": 1780000000, "sender_user": _telegram_user(101)}
    elif variant == "wrong_chat":
        changes["chat"] = {"id": -10013, "type": "supergroup", "title": "Other chat"}
    elif variant == "mixed_board_ids":
        markup["inline_keyboard"][0][1]["callback_data"] = "board_close:12"
    else:
        changes["via_bot"] = _telegram_user(200, is_bot=True)

    assert not await board_handler.try_handle_board_reply(_reply_update(case, markup, **changes), case.context)
    case.bind.assert_not_awaited()
    case.append.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "notice"),
    [
        ("pending", "Повторите ответ"),
        ("legacy_pending", "Повторите ответ"),
        ("closed", "Доска закрыта"),
        ("binding_refused", "Идея не добавлена"),
        ("storage_failed", "Идея не добавлена"),
        ("notice_failed", "Повторите ответ"),
        ("edited", None),
        ("command", None),
    ],
)
async def test_registered_board_ingress_keeps_replies_out_of_generic_handlers(inline_board, caplog, status, notice):
    case = inline_board
    application = Application.builder().token("914:offline").build()
    application.bot._bot_user = User(case.bot.id, "Test", is_bot=True, username="test_bot")
    application._initialized = True
    messages.register(application)
    ordinary = AsyncMock()

    async def expect_ordinary(update, context):
        await ordinary(update, context)
        raise ApplicationHandlerStop

    application.add_handler(MessageHandler(filters.REPLY, expect_ordinary, block=True), group=-100)

    markup = board_handler._active_keyboard(11)
    if status in {"pending", "notice_failed", "legacy_pending"}:
        label = t("inline.board_activated", "ru") if status == "legacy_pending" else t("inline.loading", "en")
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data="board_link:pending")]])
    elif status == "closed":
        markup = board_handler._closed_keyboard()
    elif status == "binding_refused":
        case.bind.return_value = None
    elif status == "storage_failed":
        boards_repo.get_board_by_chat_msg.side_effect = RuntimeError("An idea")

    if status == "notice_failed":
        case.bot.send_message.side_effect = RuntimeError("An idea")

    update = _reply_update(case, markup.to_dict(), edited=status == "edited", command=status == "command")
    await application.process_update(update)

    if status == "command":
        ordinary.assert_awaited_once()
    else:
        ordinary.assert_not_awaited()
    if notice:
        case.bot.send_message.assert_awaited_once()
        sent = case.bot.send_message.await_args.kwargs
        assert notice in sent["text"]
        assert sent["reply_parameters"] is None
        assert "An idea" not in sent["text"]
    else:
        case.bot.send_message.assert_not_awaited()
    case.append.assert_not_awaited()
    assert "An idea" not in caplog.text


@pytest.mark.asyncio
async def test_already_bound_board_accepts_reply_without_a_keyboard(inline_board):
    case = inline_board
    boards_repo.get_board_by_chat_msg.return_value = case.board
    assert await board_handler.try_handle_board_reply(_reply_update(case, None), case.context)
    case.bind.assert_not_awaited()
    case.append.assert_awaited_once_with(board_id=11, user_name="Member", text="An idea", message_id=43)


@pytest.mark.asyncio
@pytest.mark.parametrize("admitted", [True, False])
async def test_synthesis_admission_releases_reply_after_saving_idea(inline_board, monkeypatch, admitted):
    case = inline_board
    started = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(**kwargs):
        case.append.assert_awaited_once()
        assert kwargs["updated_entries"] == case.append.return_value
        started.set()
        await release.wait()

    monkeypatch.setattr(board_handler, "_maybe_synthesize", synthesize)
    monkeypatch.setattr(case.task_manager, "MAX_TASKS", int(admitted))
    markup = board_handler._active_keyboard(11).to_dict()
    try:
        assert await asyncio.wait_for(
            board_handler.try_handle_board_reply(_reply_update(case, markup), case.context), timeout=1
        )
        case.append.assert_awaited_once_with(board_id=11, user_name="Member", text="An idea", message_id=43)
        if admitted:
            await asyncio.wait_for(started.wait(), timeout=1)
        else:
            assert case.task_manager.metrics_snapshot()["rejected_total"] == 1
            assert not started.is_set()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_closed_board_formats_literal_summary_and_reserves_footer(close_input):
    case = close_input
    case.board["topic"] = "<&>" * 1500
    case.board["last_summary"] = "first <unsafe> & 🧪 " + "<&>" * 3000
    await handle_board_close_callback(case.update, case.context)
    text = case.bot.edit_message_text.await_args.kwargs["text"]
    assert "first &lt;unsafe&gt; &amp; 🧪" in text
    assert "<unsafe>" not in text and "<&>" not in text
    assert text.endswith("<i>Итого: 0 идей • Доска закрыта</i>")
    assert fits_telegram_html(text, 4000)


def test_active_board_formats_literal_summary_and_reserves_footer():
    text, keyboard = board_handler._render_board_card("<Ideas>", "idea <tag> & 🧪 " + "&" * 5000, 2, 11)
    assert "<b>&lt;Ideas&gt;</b>" in text
    assert "idea &lt;tag&gt; &amp; 🧪" in text
    assert text.endswith("<i>Обновлено • 2 идей от участников</i>")
    assert fits_telegram_html(text, 4000)
    assert keyboard.inline_keyboard[0][0].callback_data == "board_refresh:11"
