from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _offline_state_hydration(monkeypatch):
    monkeypatch.setattr("app.repos.users.load_user_state", AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_new_chat_command():
    update = MagicMock()
    context = MagicMock()

    update.effective_user.id = 12345
    update.effective_chat.id = 67890
    update.update_id = 11111
    update.message.reply_text = AsyncMock()

    with (
        patch("app.handlers.commands.get_user_chat", new_callable=AsyncMock) as full_read,
        patch("app.handlers.commands.reset_active_topic", new=AsyncMock(return_value=True)) as reset,
        patch("app.utils.decorators.is_authorized", new_callable=AsyncMock) as mock_auth,
        patch("app.utils.decorators.set_request_id"),
    ):
        mock_auth.return_value = True

        from app.handlers.commands import new_chat_command

        await new_chat_command(update, context)

        full_read.assert_not_awaited()
        reset.assert_awaited_once_with(12345, research="keep")

        update.message.reply_text.assert_called_once()
        args, kwargs = update.message.reply_text.call_args
        assert "Новый чат" in args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [False, None])
async def test_unconfirmed_new_chat_never_acknowledges_success_or_retires_retry(receipt, monkeypatch):
    from app import state
    from app.handlers import commands
    from app.i18n import t

    update = MagicMock()
    update.effective_user = SimpleNamespace(id=12345, language_code="ru")
    update.message.reply_text = AsyncMock()
    context = SimpleNamespace(user_data={"voice_pending_fixture": "keep"})
    reset = AsyncMock(return_value=receipt)
    monkeypatch.setattr(commands, "reset_active_topic", reset)
    clear = MagicMock()
    monkeypatch.setattr(state, "clear_retry_request", clear)
    leave = AsyncMock()
    monkeypatch.setattr(commands, "leave_tarot_for_chat", leave)
    await commands.new_chat_command.__wrapped__(update, context)
    reset.assert_awaited_once_with(12345, research="keep")
    update.message.reply_text.assert_awaited_once_with(
        t("chat.reset_unconfirmed", "ru") if receipt is None else "❌ Не удалось начать новый чат. Попробуйте снова."
    )
    clear.assert_not_called()
    leave.assert_not_awaited()
    assert context.user_data == {"voice_pending_fixture": "keep"}


@pytest.mark.asyncio
async def test_games_command_private_chat_uses_web_app_button():
    update = MagicMock()
    context = MagicMock()
    context.bot.username = "b0b_bot"
    context.user_data = {}
    update.effective_user.id = 12345
    update.effective_chat.id = 67890
    update.effective_chat.type = "private"
    update.update_id = 22222
    update.message.text = "/games"
    update.message.reply_text = AsyncMock()
    update.callback_query = None

    with (
        patch("app.config.settings", SimpleNamespace(GAME_HUB_URL="https://games.tri.mom")),
        patch("app.utils.decorators.is_authorized", new_callable=AsyncMock, return_value=True),
        patch("app.utils.decorators.set_request_id"),
    ):
        from app.handlers.commands import games_command

        await games_command(update, context)

    update.message.reply_text.assert_awaited_once()
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    button = keyboard.inline_keyboard[0][0]
    assert button.web_app.url == "https://games.tri.mom"
    assert button.url is None


@pytest.mark.asyncio
async def test_games_command_group_chat_uses_direct_link_button():
    update = MagicMock()
    context = MagicMock()
    context.bot.username = "b0b_bot"
    context.user_data = {}
    update.effective_user.id = 12345
    update.effective_chat.id = -1001
    update.effective_chat.type = "supergroup"
    update.update_id = 33333
    update.message.text = "/games"
    update.message.reply_text = AsyncMock()
    update.callback_query = None

    settings = SimpleNamespace(
        GAME_HUB_URL="https://games.tri.mom",
        GAME_HUB_DIRECT_LINK="https://t.me/b0b_bot/games",
        GAME_HUB_MINIAPP_SHORT_NAME="games",
    )
    with (
        patch("app.config.settings", settings),
        patch("app.utils.decorators.is_authorized", new_callable=AsyncMock, return_value=True),
        patch("app.utils.decorators.set_request_id"),
    ):
        from app.handlers.commands import games_command

        await games_command(update, context)

    update.message.reply_text.assert_awaited_once()
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    button = keyboard.inline_keyboard[0][0]
    assert button.url == "https://t.me/b0b_bot/games"
    assert button.web_app is None


@pytest.mark.asyncio
async def test_live_unavailable_message_does_not_expose_server_configuration(monkeypatch):
    update = MagicMock()
    context = MagicMock()
    update.effective_user.id = 12345
    update.effective_chat.id = 67890
    update.update_id = 44444
    update.message.reply_text = AsyncMock()
    monkeypatch.delenv("WEBHOOK_URL", raising=False)

    with (
        patch("app.utils.decorators.is_authorized", new_callable=AsyncMock, return_value=True),
        patch("app.utils.decorators.set_request_id"),
    ):
        from app.handlers.commands import live_command

        await live_command(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert "WEBHOOK_URL" not in text
    assert "HTTPS" not in text
    assert "попробуйте позже" in text.lower()
