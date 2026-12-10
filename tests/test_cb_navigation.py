"""Tests for app.handlers.cb_navigation — navigation and menu callbacks."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Update


@pytest.fixture(autouse=True)
def _offline_state_hydration(monkeypatch):
    monkeypatch.setattr("app.repos.users.load_user_state", AsyncMock(return_value=None))


def _make_update(callback_data: str, user_id: int = 42):
    """Build a mock Update with given callback_data."""
    update = MagicMock()
    query = MagicMock()
    update.callback_query = query
    query.data = callback_data
    query.from_user.id = user_id
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    return update, query


def _decode_callback(data, bot, *, date=0):
    return Update.de_json(
        {
            "update_id": 1,
            "callback_query": {
                "id": "menu-click",
                "chat_instance": "private-chat",
                "from": {"id": 42, "first_name": "Member", "is_bot": False},
                "data": data,
                "message": {"message_id": 2, "date": date, "chat": {"id": 42, "type": "private"}},
            },
        },
        bot,
    )


class TestNewTopicCallback:
    @pytest.mark.asyncio
    async def test_deleted_keyboard_is_acknowledged_without_resetting_chat(self, monkeypatch):
        from app.handlers import cb_navigation

        bot = SimpleNamespace(answer_callback_query=AsyncMock())
        update = _decode_callback("new_topic", bot)
        reader = AsyncMock()
        monkeypatch.setattr(cb_navigation, "get_user_chat", reader)

        assert not update.callback_query.message.is_accessible
        await cb_navigation.new_topic_callback(update, SimpleNamespace())

        bot.answer_callback_query.assert_awaited_once()
        reader.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_busy_user_rejected(self):
        from app.handlers.cb_navigation import new_topic_callback

        update, query = _make_update("new_topic")

        with patch("app.handlers.cb_navigation._is_user_busy", return_value=True):
            await new_topic_callback(update, MagicMock())

        query.answer.assert_awaited()

    @pytest.mark.asyncio
    async def test_clears_chat_context(self):
        from app.handlers.cb_navigation import new_topic_callback

        update, query = _make_update("new_topic")

        mock_chat_state = MagicMock()
        mock_chat_state.history = [{"role": "user", "parts": ["hello"]}]
        mock_chat_state.token_count = 100
        mock_chat_state.is_deep_dive = True
        mock_chat_state.deep_dive_thread_id = "abc"
        mock_chat_state.context_summary = "some summary"

        with (
            patch("app.handlers.cb_navigation._is_user_busy", return_value=False),
            patch(
                "app.handlers.cb_navigation.get_user_chat",
                new_callable=AsyncMock,
                return_value=mock_chat_state,
            ),
            patch("app.handlers.cb_navigation.update_user_chat", new_callable=AsyncMock) as mock_update,
        ):
            await new_topic_callback(update, MagicMock())

        assert mock_chat_state.history == []
        assert mock_chat_state.token_count == 0
        assert mock_chat_state.system_prompt is None
        assert mock_chat_state.context_summary is None
        mock_update.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "data", "initial_answer"),
    [
        ("new_topic_callback", "new_topic", "..."),
        ("new_chat_callback", "new_chat", None),
        ("deep_dive_callback", "deepdive:new_topic", ""),
        ("deep_dive_callback", "deepdive:exit_search", ""),
        ("toggle_search_callback", "toggle_search", None),
    ],
)
@pytest.mark.parametrize(
    ("language", "alert"),
    [
        ("ru", "Не удалось сохранить изменения. Попробуйте ещё раз."),
        ("en", "Could not save the change. Please try again."),
    ],
)
async def test_stale_chat_write_preserves_menu_and_retry(handler, data, initial_answer, language, alert, monkeypatch):
    from telegram import Message

    from app.handlers import cb_navigation

    update, query = _make_update(data)
    update.effective_user.language_code = language
    query.message = MagicMock(spec=Message, is_accessible=True)
    query.message.reply_text = AsyncMock()
    snapshot = SimpleNamespace(history=[{"role": "user"}], search_enabled=True, thinking_level="low", model=None)
    save = AsyncMock(return_value=False)
    clear_retry = MagicMock()
    leave_tarot = AsyncMock()
    menu = AsyncMock(return_value=("menu", "HTML", None))
    monkeypatch.setattr(cb_navigation, "get_user_chat", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(cb_navigation, "update_user_chat", save)
    monkeypatch.setattr(cb_navigation, "leave_tarot_for_chat", leave_tarot)
    monkeypatch.setattr(cb_navigation.state, "clear_retry_request", clear_retry)
    monkeypatch.setattr(cb_navigation, "_is_user_busy", lambda _user_id: False)
    monkeypatch.setattr(cb_navigation.menus, "get_start_menu_content", menu)

    await getattr(cb_navigation, handler)(update, SimpleNamespace())

    save.assert_awaited_once_with(42, snapshot)
    if initial_answer is None:
        query.answer.assert_awaited_once_with(alert, show_alert=True)
        query.message.reply_text.assert_not_awaited()
    else:
        args = (initial_answer,) if initial_answer else ()
        query.answer.assert_awaited_once_with(*args)
        query.message.reply_text.assert_awaited_once_with(alert)
    query.edit_message_text.assert_not_awaited()
    query.edit_message_reply_markup.assert_not_awaited()
    clear_retry.assert_not_called()
    leave_tarot.assert_not_awaited()
    menu.assert_not_awaited()


class TestModelMenuCallback:
    @pytest.mark.asyncio
    async def test_edits_message_with_menu(self):
        from app.handlers.cb_navigation import model_menu_callback

        update, query = _make_update("model_menu")
        context = MagicMock()

        mock_chat_state = MagicMock()

        with (
            patch(
                "app.handlers.cb_navigation.get_chat_settings",
                new_callable=AsyncMock,
                return_value=mock_chat_state,
            ),
            patch("app.handlers.cb_navigation.menus") as mock_menus,
        ):
            mock_menus.get_model_menu_content.return_value = (
                "Model Menu",
                "Markdown",
                MagicMock(),
            )

            await model_menu_callback(update, context)

        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()


class TestToggleSearchCallback:
    @pytest.mark.asyncio
    async def test_toggles_search_enabled(self):
        from app.handlers.cb_navigation import toggle_search_callback

        update, query = _make_update("toggle_search")

        mock_chat_state = MagicMock()
        mock_chat_state.search_enabled = False

        with (
            patch(
                "app.handlers.cb_navigation.get_user_chat",
                new_callable=AsyncMock,
                return_value=mock_chat_state,
            ),
            patch("app.handlers.cb_navigation.update_user_chat", new_callable=AsyncMock) as mock_update,
        ):
            await toggle_search_callback(update, MagicMock())

        assert mock_chat_state.search_enabled is True
        mock_update.assert_awaited_once()


class TestToggleLtmCallback:
    @pytest.mark.asyncio
    async def test_uses_dedicated_consent_write_and_cancels_old_tasks(self):
        from app.handlers.cb_navigation import toggle_ltm_callback

        update, query = _make_update("toggle_ltm")
        update.effective_user.language_code = "ru"
        chat_state = MagicMock(ltm_enabled=True, memory_epoch=5)

        with (
            patch("app.handlers.cb_navigation._is_user_busy", return_value=False),
            patch(
                "app.handlers.cb_navigation.get_user_chat",
                new_callable=AsyncMock,
                return_value=chat_state,
            ),
            patch(
                "app.handlers.cb_navigation.set_ltm_enabled",
                new_callable=AsyncMock,
                return_value=6,
            ) as set_consent,
            patch("app.handlers.cb_navigation.update_user_chat", new_callable=AsyncMock) as full_save,
            patch(
                "app.repos.memory_autosave.cancel_user_memory_tasks",
                new_callable=AsyncMock,
            ) as cancel_tasks,
            patch(
                "app.handlers.cb_navigation._build_settings_view",
                return_value=("settings", None, MagicMock()),
            ),
        ):
            await toggle_ltm_callback(update, MagicMock())

        set_consent.assert_awaited_once_with(42, False)
        cancel_tasks.assert_awaited_once_with(42)
        full_save.assert_not_awaited()
        assert chat_state.ltm_enabled is False
        assert chat_state.memory_epoch == 6


class TestDeepDiveCallback:
    @pytest.mark.asyncio
    async def test_incomplete_payload_is_acknowledged_without_loading_chat(self, monkeypatch):
        from app.handlers import cb_navigation

        update, query = _make_update("deepdive:")
        reader = AsyncMock()
        monkeypatch.setattr(cb_navigation, "get_user_chat", reader)

        await cb_navigation.deep_dive_callback(update, SimpleNamespace())

        query.answer.assert_awaited_once()
        reader.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_busy_user_rejected(self):
        from app.handlers.cb_navigation import deep_dive_callback

        update, query = _make_update("deep_dive:exit")

        with patch("app.handlers.cb_navigation._is_user_busy", return_value=True):
            await deep_dive_callback(update, MagicMock())

        query.answer.assert_awaited()


class TestHelpNavigation:
    @pytest.mark.asyncio
    async def test_explicit_help_language_survives_telegram_locale(self):
        from app.bot_commands import render_help_overview
        from app.handlers.cb_navigation import help_callback

        update, query = _make_update("help:en")
        update.effective_user.language_code = "ru"
        context = MagicMock()
        context.user_data = {}

        await help_callback(update, context)

        assert context.user_data["help_lang"] == "en"
        assert query.edit_message_text.await_args.args[0] == render_help_overview("en")
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        callback_data = [button.callback_data for row in markup.inline_keyboard for button in row]
        assert "help_topic:en:chat" in callback_data
        assert "start_menu" in callback_data

    @pytest.mark.asyncio
    async def test_help_topic_back_button_keeps_explicit_language(self):
        from app.bot_commands import render_help_topic
        from app.handlers.cb_navigation import help_topic_callback

        update, query = _make_update("help_topic:en:games")
        update.effective_user.language_code = "ru"
        context = MagicMock()
        context.user_data = {}

        await help_topic_callback(update, context)

        assert query.edit_message_text.await_args.args[0] == render_help_topic("games", "en")
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].callback_data == "help:en"

    @pytest.mark.asyncio
    async def test_legacy_help_topic_uses_saved_language(self):
        from app.bot_commands import render_help_topic
        from app.handlers.cb_navigation import help_topic_callback

        update, query = _make_update("help_topic:games")
        update.effective_user.language_code = "ru"
        context = MagicMock()
        context.user_data = {"help_lang": "en"}

        await help_topic_callback(update, context)

        assert query.edit_message_text.await_args.args[0] == render_help_topic("games", "en")


@pytest.mark.asyncio
async def test_deleted_documents_button_preserves_new_upload_confirmation(monkeypatch):
    from app.handlers import cb_navigation, msg_document

    bot = SimpleNamespace(answer_callback_query=AsyncMock(), edit_message_text=AsyncMock())
    update = _decode_callback("open_documents", bot)
    confirmation = {"user_id": 42, "file_unique_id": "new-upload"}
    context = SimpleNamespace(user_data={msg_document._DUPLICATE_UPLOAD_KEY: confirmation})
    menu = AsyncMock()
    monkeypatch.setattr(cb_navigation.menus, "get_documents_menu_content", menu)

    await cb_navigation.open_documents_callback(update, context)

    assert context.user_data[msg_document._DUPLICATE_UPLOAD_KEY] is confirmation
    bot.answer_callback_query.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
    menu.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_conversation_page_preserves_postgres_offset_boundary(monkeypatch, overflow):
    from app.handlers import cb_conversations, menus

    last_page = (2**63 - 1) // 5 + 1
    page = last_page + int(overflow)
    bot = SimpleNamespace(answer_callback_query=AsyncMock(), edit_message_text=AsyncMock())
    update = _decode_callback(f"conv_page:{page}", bot, date=1780000000)
    conversations = AsyncMock(return_value=[])
    count = AsyncMock(return_value=0)
    monkeypatch.setattr(menus, "get_user_conversations", conversations)
    monkeypatch.setattr(menus, "get_conversation_count", count)

    await cb_conversations.conv_page_callback(update, SimpleNamespace())

    bot.answer_callback_query.assert_awaited_once()
    assert "Сохранённые беседы" in bot.edit_message_text.await_args.kwargs["text"]
    if overflow:
        conversations.assert_not_awaited()
        count.assert_not_awaited()
    else:
        conversations.assert_awaited_once_with(42, 5, (last_page - 1) * 5)
        count.assert_awaited_once_with(42)


class TestExports:
    def test_all_exports_present(self):
        from app.handlers.cb_navigation import __all__

        expected = [
            "deep_dive_callback",
            "help_callback",
            "help_topic_callback",
            "model_menu_callback",
            "new_chat_callback",
            "new_topic_callback",
            "open_conversations_callback",
            "open_documents_callback",
            "toggle_search_callback",
        ]
        for name in expected:
            assert name in __all__, f"{name} missing from __all__"
