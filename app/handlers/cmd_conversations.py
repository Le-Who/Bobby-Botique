"""Conversation management commands: save, list, switch, rename, delete."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes

from app.handlers import menus
from app.metrics import role_conv_metrics
from app.repos.conversations import (
    rename_conversation,
    save_conversation,
    switch_to_conversation,
)
from app.utils.decorators import authorized_only


@authorized_only
async def save_conversation_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сохранить текущую беседу"""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    user_id = user.id

    title = " ".join(context.args) if context.args else None
    conv_id = await save_conversation(user_id, title)
    if conv_id:
        await role_conv_metrics.record_conversation_saved()
        await message.reply_text(f"✅ Беседа сохранена с ID: {conv_id}")
    else:
        await message.reply_text("❌ Ошибка при сохранении беседы")


@authorized_only
async def conversations_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать список сохранённых бесед"""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    user_id = user.id

    page = 1
    if context.args and context.args[0].isdigit():
        page = int(context.args[0])

    text, parse_mode, reply_markup = await menus.get_conversations_menu_content(user_id, page)

    if reply_markup is None:
        await message.reply_text(text)
    else:
        await message.reply_text(text, parse_mode=parse_mode, reply_markup=reply_markup)


@authorized_only
async def switch_conversation_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переключиться на беседу"""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    user_id = user.id

    args = context.args
    if not args or not args[0].isdigit():
        await message.reply_text(
            "Использование: /switch <ID беседы>\n\nИспользуйте /conversations для просмотра списка бесед."
        )
        return

    conv_id = int(args[0])
    success = await switch_to_conversation(user_id, conv_id)

    if success:
        from app.handlers.tarot_chat import leave_tarot_for_chat, owns_tarot_chat

        left_tarot = owns_tarot_chat(message.chat, user_id) and await leave_tarot_for_chat(user_id, None)
        await role_conv_metrics.record_conversation_switched()
        confirmation = f"✅ Переключились на беседу {conv_id}"
        if left_tarot:
            await message.reply_text(confirmation, reply_markup=ReplyKeyboardRemove())
        else:
            await message.reply_text(confirmation)
    else:
        await message.reply_text("❌ Беседа не найдена или у вас нет доступа к ней")


@authorized_only
async def rename_conversation_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переименовать беседу"""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    user_id = user.id

    args = context.args
    if not args or len(args) < 2 or not args[0].isdigit():
        await message.reply_text("Использование: /rename <ID беседы> <новое название>")
        return

    conv_id = int(args[0])
    new_title = " ".join(args[1:])

    if len(new_title) > 100:
        await message.reply_text("❌ Название беседы слишком длинное (максимум 100 символов)")
        return

    success = await rename_conversation(user_id, conv_id, new_title)

    if success:
        await role_conv_metrics.record_conversation_renamed()
        await message.reply_text(f"✅ Беседа {conv_id} переименована в '{new_title}'")
    else:
        await message.reply_text("❌ Беседа не найдена или у вас нет доступа к ней")


@authorized_only
async def delete_conversation_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удалить беседу"""
    message = update.message
    if message is None:
        return

    args = context.args
    if not args or not args[0].isdigit():
        await message.reply_text(
            "Использование: /delete <ID беседы>\n\nИспользуйте /conversations для просмотра списка бесед."
        )
        return

    conv_id = int(args[0])

    keyboard = [
        [InlineKeyboardButton("✅ Да, удалить", callback_data=f"conv_delete_confirm:{conv_id}")],
        [InlineKeyboardButton("❌ Отмена", callback_data="conv_delete_cancel")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await message.reply_text(
        f"⚠️ Вы уверены, что хотите удалить беседу {conv_id}?\n\nЭто действие нельзя отменить!",
        reply_markup=reply_markup,
    )
