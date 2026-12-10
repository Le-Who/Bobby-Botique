"""Tests for app.handlers.cb_ai_actions — heavy AI action callbacks."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Bot, CallbackQuery, Chat, InaccessibleMessage, Message, Update, User


@pytest.mark.asyncio
@pytest.mark.parametrize("inaccessible", [False, True], ids=["inline", "inaccessible"])
@pytest.mark.parametrize(
    ("handler_name", "data"),
    [
        ("complex_search_callback", "complex:cancel"),
        ("complex_search_callback", "complex:confirm"),
        ("fallback_callback", "fallback:cancel"),
        ("fallback_callback", "fallback:confirm"),
        ("retry_last_callback", "retry_last"),
        ("continue_stream_callback", "continue_stream"),
        ("tts_reply_callback", "tts_reply"),
    ],
)
async def test_ai_callback_answers_once_when_telegram_message_is_unavailable(handler_name, data, inaccessible):
    from app.handlers import cb_ai_actions

    user = User(id=42, first_name="Offline", is_bot=False, language_code="en-US")
    message = InaccessibleMessage(Chat(id=42, type=Chat.PRIVATE), 100) if inaccessible else None
    query = CallbackQuery(
        id="offline-callback",
        from_user=user,
        chat_instance="offline-chat",
        message=message,
        inline_message_id=None if inaccessible else "offline-inline-message",
        data=data,
    )
    bot = MagicMock(spec=Bot)
    query.set_bot(bot)
    with (
        patch("app.handlers.cb_ai_actions.state") as callback_state,
        patch("app.state.ensure_state_loaded", new_callable=AsyncMock) as load_state,
        patch("app.handlers.cb_ai_actions.get_user_chat", new_callable=AsyncMock) as get_chat,
        patch("app.repos.chats.get_voice_reply_settings", new_callable=AsyncMock) as get_tts_chat,
        patch("app.handlers.cb_ai_actions._schedule_ai_callback", new_callable=AsyncMock) as schedule,
    ):
        await getattr(cb_ai_actions, handler_name)(Update(1, callback_query=query), MagicMock())

    bot.answer_callback_query.assert_awaited_once()
    text = bot.answer_callback_query.await_args.kwargs["text"]
    assert text and any(word in text.lower() for word in ("message", "request"))
    assert len(bot.mock_calls) == 1
    assert not callback_state.mock_calls
    load_state.assert_not_awaited()
    get_chat.assert_not_awaited()
    get_tts_chat.assert_not_awaited()
    schedule.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["owned", "different-chat", "inline"])
async def test_long_wait_cancellation_requires_the_placeholder_identity_even_if_it_cannot_edit(monkeypatch, case):
    from app import state
    from app.handlers.cb_ai_actions import cancel_long_wait_callback
    from app.utils import heartbeat

    user = User(id=424242, first_name="Offline", is_bot=False, language_code="en")
    chat = Chat(id=-424242, type=Chat.GROUP)
    message_id = 100
    message = None if case == "inline" else InaccessibleMessage(chat, message_id)
    query = CallbackQuery(
        "offline-callback",
        user,
        "offline-chat",
        message=message,
        inline_message_id="offline-inline-message" if case == "inline" else None,
        data=f"retry_wait:{message_id}",
    )
    bot = MagicMock(spec=Bot)
    query.set_bot(bot)
    owner = asyncio.create_task(asyncio.Event().wait())
    state.register_active_task(user.id, owner)
    state.set_last_bot_message(user.id, message_id, chat.id - 1 if case == "different-chat" else chat.id)
    monkeypatch.setitem(heartbeat._HEARTBEAT_OWNERS, (chat.id, message_id), asyncio.Event())
    try:
        await cancel_long_wait_callback(Update(1, callback_query=query), MagicMock())
        assert owner.cancelled() is (case == "owned")
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        state.clear_active_task(user.id)
        state.clear_last_bot_message(user.id)

    bot.answer_callback_query.assert_awaited_once()
    text = bot.answer_callback_query.await_args.kwargs["text"]
    if case == "owned":
        assert text == "Request stopped"
    else:
        assert text != "Request stopped"
    bot.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "data", "operation"),
    [
        ("complex_search_callback", "complex:cancel", "delete_message"),
        ("fallback_callback", "fallback:cancel", "edit_message_text"),
    ],
)
async def test_ai_cancellation_mutates_the_accessible_telegram_message(handler_name, data, operation):
    from app.handlers import cb_ai_actions

    bot = MagicMock(spec=Bot)
    message = Message(100, datetime(2026, 12, 2, tzinfo=UTC), Chat(42, Chat.PRIVATE))
    message.set_bot(bot)
    query = CallbackQuery("offline-callback", User(42, "Offline", False), "offline-chat", message=message, data=data)
    query.set_bot(bot)

    await getattr(cb_ai_actions, handler_name)(Update(1, callback_query=query), MagicMock())

    bot.answer_callback_query.assert_awaited_once()
    method = getattr(bot, operation)
    method.assert_awaited_once()
    assert method.await_args.kwargs["message_id"] == message.message_id
    assert method.await_args.kwargs["chat_id"] == message.chat_id


def _make_update(callback_data: str, user_id: int = 42):
    """Build a mock Update with given callback_data."""
    update = MagicMock()
    query = MagicMock()
    update.callback_query = query
    query.data = callback_data
    query.id = "abc123"
    query.from_user.id = user_id
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message = MagicMock()
    query.message.chat.id = user_id
    query.message.chat.type = "private"
    query.message.reply_text = AsyncMock()
    query.message.message_id = 100
    query.message.delete = AsyncMock()
    query.message.edit_text = AsyncMock()
    query.message.reply_to_message = None
    return update, query


class TestComplexSearchCallback:
    @pytest.mark.asyncio
    async def test_cancel_action_deletes_message(self):
        """When action is 'cancel', the placeholder message should be deleted."""
        from app.handlers.cb_ai_actions import complex_search_callback

        update, query = _make_update("complex_search:cancel")

        with patch("app.handlers.cb_ai_actions.set_request_id"):
            await complex_search_callback(update, MagicMock())

        query.message.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_original_message_shows_error(self):
        """If no original message can be found, an error should be shown."""
        from app.handlers.cb_ai_actions import complex_search_callback

        update, query = _make_update("complex_search:confirm")
        query.message.reply_to_message = None

        context = MagicMock()
        context.user_data = {}

        with patch("app.handlers.cb_ai_actions.set_request_id"):
            await complex_search_callback(update, context)

        query.message.edit_text.assert_awaited_once()
        error_text = query.message.edit_text.call_args[0][0]
        assert "не удалось" in error_text.lower() or "оригинальное" in error_text.lower()


class TestFallbackCallback:
    @pytest.mark.asyncio
    async def test_cancel_action_edits_message(self):
        """When action is 'cancel', the message should show cancellation text."""
        from app.handlers.cb_ai_actions import fallback_callback

        update, query = _make_update("fallback:cancel")

        with patch("app.handlers.cb_ai_actions.set_request_id"):
            await fallback_callback(update, MagicMock())

        query.message.edit_text.assert_awaited_once()
        assert "отмен" in query.message.edit_text.call_args[0][0].lower()

    @pytest.mark.asyncio
    async def test_missing_original_message_shows_error(self):
        from app.handlers.cb_ai_actions import fallback_callback

        update, query = _make_update("fallback:confirm")
        query.message.reply_to_message = None
        context = MagicMock()
        context.user_data = {}

        with patch("app.handlers.cb_ai_actions.set_request_id"):
            await fallback_callback(update, context)

        query.message.edit_text.assert_awaited_once()
        error_text = query.message.edit_text.call_args[0][0]
        assert "не удалось" in error_text.lower() or "оригинальное" in error_text.lower()


class TestRetryLastCallback:
    @pytest.mark.asyncio
    async def test_no_last_message_shows_error(self):
        from app.handlers.cb_ai_actions import retry_last_callback

        update, query = _make_update("retry_last")

        with (
            patch(
                "app.handlers.cb_ai_actions.get_user_chat",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch("app.handlers.cb_ai_actions.state"),
            patch("app.state.ensure_state_loaded", new_callable=AsyncMock),
            patch("app.state.get_last_sent_message", return_value=None),
        ):
            await retry_last_callback(update, MagicMock())

        query.edit_message_text.assert_awaited_once()
        error_text = query.edit_message_text.call_args[0][0]
        assert "нет запроса" in error_text.lower()


class TestContinueStreamCallback:
    @pytest.mark.asyncio
    async def test_does_not_duplicate_already_persisted_partial_model_turn(self):
        from app import state
        from app.handlers.cb_ai_actions import continue_stream_callback
        from app.prompt_registry import prompt_scope

        update, query = _make_update("continue_stream")
        query.message.text = "A sufficiently long partial model response"
        chat_state = MagicMock()
        chat_state.private_data_blocked = False
        chat_state.memory_epoch = 0
        chat_state.branch_id = None
        chat_state.history = [
            {"role": "user", "parts": ["question"]},
            {"role": "model", "parts": ["A sufficiently **long** partial model response"]},
        ]
        scheduled: list[asyncio.Task] = []

        def schedule(coro, **kwargs):
            task = asyncio.get_running_loop().create_task(coro, **kwargs)
            scheduled.append(task)
            return task

        def discard_metric(coro):
            coro.close()

        with (
            prompt_scope(overrides={"chat.continue": "Edited continuation request"}, revision=100),
            patch("app.handlers.cb_ai_actions.set_request_id"),
            patch("app.handlers.cb_ai_actions.set_user_context"),
            patch.object(state, "USER_STATES", state._UserStateStore()),
            patch.object(state, "_LAST_BOT_MESSAGE", {}),
            patch("app.handlers.cb_ai_actions.state.get_user_lock", return_value=asyncio.Lock()),
            patch("app.handlers.cb_ai_actions.get_user_chat", new_callable=AsyncMock, return_value=chat_state),
            patch("app.handlers.cb_ai_actions.asyncio.create_task", side_effect=schedule),
            patch("app.handlers.agent._handle_regular_chat", new_callable=AsyncMock) as handle_chat,
            patch("app.utils.background_tasks.submit_task", side_effect=discard_metric),
        ):
            await continue_stream_callback(update, MagicMock())
            await scheduled[0]

        handle_chat.assert_awaited_once()
        assert handle_chat.await_args.args[2] == "Edited continuation request"
        assert chat_state.history == [
            {"role": "user", "parts": ["question"]},
            {"role": "model", "parts": ["A sufficiently **long** partial model response"]},
        ]


class TestBusyStateToast:
    """P4: when user lock is held, handlers must show toast via a SINGLE query.answer().

    Telegram only processes the first answerCallbackQuery per callback_query_id.
    If the handler calls query.answer() twice (once empty, once with text),
    the second call is silently ignored and the user never sees the toast.
    """

    @pytest.mark.asyncio
    async def test_complex_search_busy_shows_toast(self):
        from app.handlers.cb_ai_actions import complex_search_callback

        update, query = _make_update("complex_search:confirm")
        original = MagicMock()
        original.from_user.id = 42
        query.message.reply_to_message = original
        context = MagicMock()
        context.user_data = {}

        lock = AsyncMock()
        lock.locked = MagicMock(return_value=True)

        with (
            patch("app.handlers.cb_ai_actions.set_request_id"),
            patch("app.handlers.cb_ai_actions.set_user_context"),
            patch("app.handlers.cb_ai_actions.state.get_user_lock", return_value=lock),
        ):
            await complex_search_callback(update, context)

        assert query.answer.await_count == 1, f"query.answer() called {query.answer.await_count} times, expected 1"
        first_call_args = query.answer.call_args_list[0]
        assert "⏳" in str(first_call_args), f"First answer() must have toast: {first_call_args}"

    @pytest.mark.asyncio
    async def test_fallback_busy_shows_toast(self):
        from app.handlers.cb_ai_actions import fallback_callback

        update, query = _make_update("fallback:confirm:gpt-4")
        original = MagicMock()
        original.from_user.id = 42
        query.message.reply_to_message = original
        context = MagicMock()
        context.user_data = {}

        lock = AsyncMock()
        lock.locked = MagicMock(return_value=True)

        with (
            patch("app.handlers.cb_ai_actions.set_request_id"),
            patch("app.handlers.cb_ai_actions.set_user_context"),
            patch("app.handlers.cb_ai_actions.state.get_user_lock", return_value=lock),
        ):
            await fallback_callback(update, context)

        assert query.answer.await_count == 1, f"query.answer() called {query.answer.await_count} times, expected 1"
        first_call_args = query.answer.call_args_list[0]
        assert "⏳" in str(first_call_args), f"First answer() must have toast: {first_call_args}"

    @pytest.mark.asyncio
    async def test_retry_busy_shows_toast(self):
        from app.handlers.cb_ai_actions import retry_last_callback

        update, query = _make_update("retry_last")

        lock = AsyncMock()
        lock.locked = MagicMock(return_value=True)

        with (
            patch("app.handlers.cb_ai_actions.set_request_id"),
            patch("app.handlers.cb_ai_actions.set_user_context"),
            patch(
                "app.handlers.cb_ai_actions.get_user_chat",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch("app.handlers.cb_ai_actions.state.get_user_lock", return_value=lock),
            patch("app.state.ensure_state_loaded", new_callable=AsyncMock),
            patch("app.state.get_last_sent_message", return_value="some previous text"),
        ):
            await retry_last_callback(update, MagicMock())

        assert query.answer.await_count == 1, f"query.answer() called {query.answer.await_count} times, expected 1"
        first_call_args = query.answer.call_args_list[0]
        assert "⏳" in str(first_call_args), f"First answer() must have toast: {first_call_args}"
        query.message.reply_text.assert_not_awaited()


class TestExports:
    def test_all_exports(self):
        from app.handlers.cb_ai_actions import __all__

        assert "complex_search_callback" in __all__
        assert "fallback_callback" in __all__
        assert "retry_last_callback" in __all__


def test_tts_code_block_stripping_preserves_surrounding_text():
    from app.handlers import cb_ai_actions

    strip_code_blocks = getattr(cb_ai_actions, "_strip_tts_code_blocks", None)
    assert strip_code_blocks is not None
    assert strip_code_blocks("До\n```python\nprint('x')\n```\nПосле") == "До\n\nПосле"
