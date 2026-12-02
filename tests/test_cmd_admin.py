"""Tests for app.handlers.cmd_admin — admin-only commands."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def make_admin_update(user_id=1, args=None):
    """Create a minimal mock Update + Context for admin commands."""
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = 100
    update.message.reply_text = AsyncMock()

    context = MagicMock()
    context.args = args or []
    return update, context


@pytest.mark.asyncio
async def test_admin_command_shows_help():
    """admin_command returns help text with list of commands."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
    ):
        from app.handlers.cmd_admin import admin_command

        await admin_command(update, context)

    update.message.reply_text.assert_awaited_once()
    reply_text = update.message.reply_text.call_args[0][0]
    assert "Админ" in reply_text or "admin" in reply_text.lower()


def test_admin_help_catalog_covers_registered_admin_surface():
    from app.handlers.cmd_admin import ADMIN_COMMAND_GROUPS, ADMIN_HELP_HIDDEN_COMMANDS

    catalog = {entry.command for group in ADMIN_COMMAND_GROUPS for entry in group.commands}
    expected = {
        "admin",
        "adduser",
        "deluser",
        "listusers",
        "keys",
        "models",
        "listmodels",
        "metrics",
        "cachestats",
        "queuestats",
        "docstats",
        "rolemetrics",
        "reloadconfig",
        "clearcache",
        "clearoldmetrics",
        "clearolddocs",
        "checkgeminikeys",
        "updatetavilykeys",
        "checktavilykeys",
        "registergroup",
        "groupstats",
        "set_dailycroc_delivery",
        "set_daily_game",
        "set_dailycroc_model",
        "dailycroc_status",
        "set_dailycroc_placeholder",
        "set_daily2048_cover",
        "set_dailytrivia_cover",
        "set_game_cover",
        "set_inline_model",
        "set_inline_thinking",
        "set_inline_tabs",
        "set_provider",
        "wordbank",
    }

    assert catalog == expected
    assert ADMIN_HELP_HIDDEN_COMMANDS == {"asr"}


@pytest.mark.asyncio
async def test_admin_command_includes_cover_commands_and_dashboard_buttons():
    update, context = make_admin_update()

    with (
        patch("app.utils.decorators.is_authorized", new_callable=AsyncMock, return_value=True),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch("app.handlers.cmd_admin.settings") as mock_settings,
    ):
        mock_settings.WEBAPP_BASE_URL = "https://bot.example.test"
        from app.handlers.cmd_admin import admin_command

        await admin_command(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert "/set_daily2048_cover" in text
    assert "/set_dailytrivia_cover" in text
    assert "/set_game_cover" in text
    markup = update.message.reply_text.await_args.kwargs["reply_markup"]
    urls = [button.web_app.url for row in markup.inline_keyboard for button in row]
    assert urls == ["https://bot.example.test/", "https://bot.example.test/admin_daily"]


@pytest.mark.asyncio
async def test_add_user_no_args():
    """add_user_command with no args shows usage."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
    ):
        from app.handlers.cmd_admin import add_user_command

        await add_user_command(update, context)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "Использование" in reply_text or "ID" in reply_text


@pytest.mark.asyncio
async def test_add_user_success():
    """add_user_command with valid ID."""
    update, context = make_admin_update(args=["999"])

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch("app.handlers.cmd_admin.authorize_user", new_callable=AsyncMock) as mock_auth,
        patch("app.handlers.cmd_admin.invalidate_user_auth_cache", new_callable=AsyncMock),
    ):
        from app.handlers.cmd_admin import add_user_command

        await add_user_command(update, context)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "999" in reply_text or "добавлен" in reply_text.lower()
    mock_auth.assert_awaited_once_with(999)


@pytest.mark.asyncio
async def test_del_user_no_args():
    """del_user_command with no args shows usage."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
    ):
        from app.handlers.cmd_admin import del_user_command

        await del_user_command(update, context)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "Использование" in reply_text or "ID" in reply_text


@pytest.mark.asyncio
async def test_list_users_command():
    """list_users_command returns user list."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch(
            "app.handlers.cmd_admin.list_authorized_users",
            new_callable=AsyncMock,
            return_value=[123, 456],
        ),
    ):
        from app.handlers.cmd_admin import list_users_command

        await list_users_command(update, context)

    update.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_cache_command():
    """clear_cache_command clears cache and reports."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch("app.handlers.cmd_admin.get_cache_stats", return_value={"size": 0}),
    ):
        from app.handlers.cmd_admin import clear_cache_command

        await clear_cache_command(update, context)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "✅" in reply_text or "кэш" in reply_text.lower() or "cache" in reply_text.lower()


@pytest.mark.asyncio
async def test_admin_command_denied_for_non_admin():
    """Admin commands deny access for non-admin users."""
    update, context = make_admin_update(user_id=999)

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=False),
    ):
        from app.handlers.cmd_admin import admin_command

        await admin_command(update, context)

    reply_text = update.message.reply_text.call_args[0][0]
    assert "нет прав" in reply_text.lower() or "❌" in reply_text


@pytest.mark.asyncio
async def test_reload_config_command():
    """reload_config_command reloads config and confirms."""
    update, context = make_admin_update()

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch("app.handlers.cmd_admin.settings") as mock_settings,
    ):
        mock_settings.reload = MagicMock()

        from app.handlers.cmd_admin import reload_config_command

        await reload_config_command(update, context)

    assert update.message.reply_text.await_count >= 1


@pytest.mark.asyncio
async def test_set_dailycroc_delivery_command_updates_runtime_switch():
    update, context = make_admin_update(args=["off"])

    with (
        patch(
            "app.utils.decorators.is_authorized",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("app.utils.decorators.is_admin", return_value=True),
        patch("app.handlers.cmd_admin.set_global_setting", new_callable=AsyncMock) as set_mock,
    ):
        from app.handlers.cmd_admin import set_dailycroc_delivery_command

        await set_dailycroc_delivery_command(update, context)

    set_mock.assert_awaited_once_with("daily_crocodile_delivery_enabled", "off")
    reply_text = update.message.reply_text.call_args[0][0]
    assert "Daily" in reply_text or "выключ" in reply_text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor", "date", "payload", "granted"),
    [
        (42, 1234, "unauthorized_add:77", True),
        (17, 1234, "unauthorized_add:77", False),
        (42, 0, "unauthorized_add:77", False),
        (42, 1234, "unauthorized_add:bad", False),
    ],
)
async def test_access_alert_grants_only_from_current_admin_message(monkeypatch, actor, date, payload, granted):
    from telegram import Update
    from telegram.error import BadRequest

    from app.handlers import cmd_admin

    bot = MagicMock()
    bot.answer_callback_query = AsyncMock()
    bot.edit_message_text = AsyncMock(side_effect=BadRequest("message to edit not found"))
    bot.id = 101
    bot.defaults = None
    update = Update.de_json(
        {
            "update_id": 1,
            "callback_query": {
                "id": "test",
                "from": {"id": actor, "is_bot": False, "first_name": "Admin"},
                "chat_instance": "test",
                "data": payload,
                "message": {"chat": {"id": 42, "type": "private"}, "date": date, "message_id": 3, "text": "Alert"},
            },
        },
        bot,
    )
    grant, invalidate, welcome = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(cmd_admin.settings, "ADMIN_ID", 42)
    monkeypatch.setattr(cmd_admin, "authorize_user", grant)
    monkeypatch.setattr(cmd_admin, "invalidate_user_auth_cache", invalidate)
    monkeypatch.setattr(cmd_admin, "_send_welcome_to_new_user", welcome)
    context = MagicMock()
    await cmd_admin.unauthorized_add_callback(update, context)

    bot.answer_callback_query.assert_awaited_once()
    if granted:
        grant.assert_awaited_once_with(77)
        invalidate.assert_awaited_once_with(77)
        welcome.assert_awaited_once_with(77, context)
        bot.edit_message_text.assert_awaited_once()
    else:
        grant.assert_not_awaited()
        invalidate.assert_not_awaited()
        welcome.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
