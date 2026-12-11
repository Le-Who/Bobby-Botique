"""
Conversation management callbacks — switch, rename, delete, pagination.
Also includes admin-only metrics refresh callback.
"""

import logging

import telegram
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app import state
from app.handlers import menus
from app.handlers.callback_input import callback_argument, callback_integer, editable_callback
from app.handlers.callbacks import _BUSY_TOAST, _is_user_busy
from app.handlers.interaction_work import begin_text_input_intent, pending_rename_id, prepare_rename_input
from app.metrics import role_conv_metrics
from app.repos.conversations import (
    delete_conversation,
    get_user_conversations,
    switch_to_conversation,
)
from app.utils.decorators import admin_only
from app.utils.formatting import TelegramFormatter


async def send_conversation_selection(
    query: telegram.CallbackQuery, user_id: int, action_prefix: str, title: str
) -> None:
    """
    Helper to send a list of conversations for selection.

    Args:
        query: The callback query object
        user_id: The user ID
        action_prefix: The prefix for the callback data (e.g. 'conv_switch_to', 'conv_delete_ask')
        title: The title text to display
    """
    conversations = await get_user_conversations(user_id, 10, 0)
    if not conversations:
        from app.utils.keyboards import error_with_back_keyboard

        await query.edit_message_text(
            "📝 У вас нет сохранённых бесед.\n\nИспользуйте /save <название> для сохранения текущей беседы.",
            reply_markup=error_with_back_keyboard("start_menu", "⬅️ Меню"),
        )
        return

    text_parts = [f"{title}\n\n"]
    buttons = []

    for conv in conversations:
        role_info = f" | {conv['role_title']}" if conv["role_title"] else ""
        created = conv["created_at"].strftime("%d.%m %H:%M") if conv["created_at"] else "Неизвестно"
        text_parts.append(f"🆔 *{conv['id']}* | {conv['title']}{role_info}\n")
        text_parts.append(f"📅 {created}\n\n")

        buttons.append(
            [
                InlineKeyboardButton(
                    f"🆔 {conv['id']} | {conv['title'][:30]}{'...' if len(conv['title']) > 30 else ''}",
                    callback_data=f"{action_prefix}:{conv['id']}",
                )
            ]
        )

    text = "".join(text_parts)

    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="conv_page:1")])

    text = "".join(text_parts)
    fmt_text, fmt_pm = TelegramFormatter.format_text(text)
    await query.edit_message_text(fmt_text, parse_mode=fmt_pm, reply_markup=InlineKeyboardMarkup(buttons))


async def conv_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработка пагинации списка бесед"""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    page = callback_integer(callback_argument(query))
    if page is None:
        return
    user_id = query.from_user.id

    text, parse_mode, reply_markup = await menus.get_conversations_menu_content(user_id, page)

    if reply_markup is None:
        await query.edit_message_text(text)
    else:
        await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)


async def conv_switch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переключение на беседу"""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    await send_conversation_selection(
        query,
        query.from_user.id,
        "conv_switch_to",
        "🔄 *Выберите беседу для переключения:*",
    )


async def conv_switch_to_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переключение на конкретную беседу"""
    query = await editable_callback(update)
    if query is None:
        return
    conv_id = _scoped_conversation_id(query, "conv_switch_to")
    if conv_id is None:
        await query.answer("❌ Беседа не найдена.")
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return
    try:
        async with state.get_user_lock(user_id):
            await state.cancel_interaction(user_id)
            success = await switch_to_conversation(user_id, conv_id)
        if success:
            from app.handlers.tarot_chat import leave_tarot_for_chat

            await leave_tarot_for_chat(user_id, query.message)
            await role_conv_metrics.record_conversation_switched()
            text, parse_mode, reply_markup = await menus.get_conversations_menu_content(user_id, 1)
            await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
            await query.answer(f"✅ Переключились на беседу ID: {conv_id}")
        else:
            from app.utils.keyboards import error_with_back_keyboard

            await query.edit_message_text(
                "❌ Ошибка при переключении на беседу.",
                reply_markup=error_with_back_keyboard("conv_page:1", "⬅️ К беседам"),
            )
            await query.answer("❌ Ошибка при переключении на беседу.")
    except Exception as e:
        logging.error("Error switching to conversation %s: %s", conv_id, e, exc_info=True)
        from app.utils.keyboards import error_with_back_keyboard

        await query.edit_message_text(
            "❌ Ошибка при переключении на беседу.",
            reply_markup=error_with_back_keyboard("conv_page:1", "⬅️ К беседам"),
        )
        await query.answer("❌ Ошибка при переключении на беседу.")


async def conv_rename_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переименование беседы"""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    await send_conversation_selection(
        query,
        query.from_user.id,
        "conv_rename_ask",
        "✏️ *Выберите беседу для переименования:*",
    )


async def conv_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаление беседы"""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    await send_conversation_selection(
        query,
        query.from_user.id,
        "conv_delete_ask",
        "🗑️ *Выберите беседу для удаления:*",
    )


async def conv_delete_ask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Спрашивает подтверждение удаления беседы"""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    conv_id = callback_integer(callback_argument(query))
    if conv_id is None:
        return

    keyboard = [
        [InlineKeyboardButton("✅ Да, удалить", callback_data=f"conv_delete_confirm:{conv_id}")],
        [InlineKeyboardButton("❌ Отмена", callback_data="conv_delete_cancel")],
    ]

    del_text = f"⚠️ **Удалить беседу {conv_id}?**\n\n🚨 **Вся история сообщений будет потеряна безвозвратно.**"
    fmt_text, fmt_pm = TelegramFormatter.format_text(del_text)
    await query.edit_message_text(
        fmt_text,
        parse_mode=fmt_pm,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def conv_rename_ask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Спрашивает новое название беседы"""
    query = await editable_callback(update)
    if query is None:
        return
    conv_id = callback_integer(callback_argument(query))
    if conv_id is None:
        await query.answer()
        return
    input_intent = begin_text_input_intent(query.from_user.id)
    await query.answer()

    owner = await prepare_rename_input(
        query.from_user.id, query, context.user_data, input_intent, "rename_conv_id", conv_id
    )
    if owner is None:
        return

    keyboard = [[InlineKeyboardButton("↩️ Отмена", callback_data=f"conv_rename_cancel:{owner.token}")]]

    await query.edit_message_text(
        f"✏️ Введите новое название для беседы {conv_id} (одной строкой):",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def conv_rename_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отмена переименования"""
    query = await editable_callback(update)
    if query is None:
        return
    data = context.user_data
    if (
        data is None
        or pending_rename_id(data, "rename_conv_id", query.message, cancel_token=callback_argument(query)) is None
    ):
        await query.answer("Запрос уже устарел.")
        return
    data.pop("rename_conv_id", None)
    await query.answer("❌ Переименование отменено")

    await send_conversation_selection(
        query,
        query.from_user.id,
        "conv_rename_ask",
        "✏️ *Выберите беседу для переименования:*",
    )


async def conv_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подтверждение удаления беседы"""
    query = await editable_callback(update)
    if query is None:
        return

    conv_id = _scoped_conversation_id(query, "conv_delete_confirm")
    if conv_id is None:
        await query.answer("❌ Беседа не найдена.")
        return
    user_id = query.from_user.id

    try:
        success = await delete_conversation(user_id, conv_id)
    except Exception as exc:
        logging.error("Conversation delete failed user=%s id=%s type=%s", user_id, conv_id, type(exc).__name__)
        success = False

    if success:
        await role_conv_metrics.record_conversation_deleted()

        text, parse_mode, reply_markup = await menus.get_conversations_menu_content(user_id, 1)
        await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)

        await query.answer(f"✅ Беседа {conv_id} удалена")
    else:
        from app.utils.keyboards import error_with_back_keyboard

        await query.edit_message_text(
            "❌ Ошибка при удалении беседы.",
            reply_markup=error_with_back_keyboard("conv_page:1", "⬅️ К беседам"),
        )
        await query.answer("❌ Ошибка при удалении беседы")


def _scoped_conversation_id(query, expected_action: str) -> int | None:
    parts = (query.data or "").split(":")
    if (
        query.from_user is None
        or len(parts) != 2
        or parts[0] != expected_action
        or not parts[1].isascii()
        or not parts[1].isdigit()
    ):
        return None
    conv_id = int(parts[1])
    return conv_id if conv_id > 0 else None


async def conv_delete_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отмена удаления беседы"""
    query = await editable_callback(update)
    if query is None:
        return

    text, parse_mode, reply_markup = await menus.get_conversations_menu_content(query.from_user.id, 1)
    await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    await query.answer("❌ Удаление отменено")


@admin_only
async def refresh_metrics_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Refreshes the metrics dashboard."""
    query = await editable_callback(update)
    if query is None:
        return

    try:
        text = await menus.get_metrics_content()
        formatted_text, parse_mode = TelegramFormatter.format_text(text)

        keyboard = [[InlineKeyboardButton("🔄 Обновить", callback_data="refresh_metrics")]]

        await query.edit_message_text(
            formatted_text,
            parse_mode=parse_mode,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        await query.answer("🔄 Метрики обновлены")

    except telegram.error.BadRequest as e:
        if "Message is not modified" in str(e):
            await query.answer("✅ Данные актуальны", show_alert=False)
        else:
            logging.error("Error refreshing metrics: %s", e)
            await query.answer("❌ Ошибка обновления")
    except Exception as e:
        logging.error("Error in refresh metrics callback: %s", e, exc_info=True)
        await query.answer("❌ Внутренняя ошибка")
