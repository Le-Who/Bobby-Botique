"""
Role management callbacks — apply, clear, create, delete, rename, detail, nav, page.
"""

import asyncio
import logging

import telegram
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app.config import settings
from app.handlers import menus
from app.handlers.callback_input import callback_argument, callback_integer, editable_callback
from app.handlers.interaction_work import (
    begin_text_input_intent,
    bind_context_text_input,
    pending_rename_id,
    prepare_rename_input,
    prepare_text_input,
    reject_busy_interaction,
)
from app.metrics import role_conv_metrics
from app.observability.content import content_fields
from app.prompt_registry import get_registry
from app.repos.chats import get_chat_settings, get_user_chat, set_chat_role, update_user_chat
from app.repos.conversations import get_role_data
from app.repos.roles import (
    delete_telegram_role,
    get_user_custom_roles,
    save_telegram_manual_role,
)
from app.repos.users import is_authorized as _is_authorized
from app.state import (
    begin_custom_role_creation,
    clear_custom_role_state,
    ensure_state_loaded,
    get_generated_role,
    get_last_custom_role_prompt,
    set_generated_role,
    set_generating_custom_role,
    set_last_custom_role_prompt,
)
from app.utils.formatting import TelegramFormatter
from app.utils.json_utils import extract_json_object


class DummyUpdate:
    """Helper class to mock an Update object for calling commands from callbacks."""

    def __init__(self, msg, user) -> None:
        self.message = msg
        self.effective_user = user


async def _edit_role_menu(query, text, parse_mode, reply_markup) -> None:
    try:
        await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except telegram.error.BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def role_rename_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    user_id = query.from_user.id
    if not await _is_authorized(user_id):
        return
    roles = await get_user_custom_roles(user_id)
    if not roles:
        await query.edit_message_text(
            "У вас пока нет кастомных ролей.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="open_roles")]]),
        )
        return
    buttons = []
    for r in roles:
        buttons.append([InlineKeyboardButton(f"✏️ {r['title']}", callback_data=f"role_rename_pick:{r['id']}")])

    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="open_roles")])
    await query.edit_message_text("Выберите роль для переименования:", reply_markup=InlineKeyboardMarkup(buttons))


async def role_rename_pick_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    role_id = callback_integer(callback_argument(query))
    if role_id is None:
        await query.answer()
        return
    input_intent = begin_text_input_intent(query.from_user.id)
    await query.answer()
    user_id = query.from_user.id
    if not await _is_authorized(user_id):
        return
    owner = await prepare_rename_input(user_id, query, context.user_data, input_intent, "rename_role_id", role_id)
    if owner is None:
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_rename_cancel:{owner.token}")]])
    await query.edit_message_text("✏️ Введите новое название роли одной строкой:", reply_markup=kb)


async def start_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    user_id = query.from_user.id
    chat_state = await get_chat_settings(user_id)

    formatted_text, parse_mode, reply_markup = await menus.get_start_menu_content(chat_state)

    await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)


async def role_apply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_role(update, clear=False)


async def role_clear_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_role(update, clear=True)


async def _change_role(update: Update, *, clear: bool) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    if await reject_busy_interaction(user_id, query.answer):
        return
    key = None if clear else callback_argument(query)
    if key == "":
        await query.answer("❌ Роль не найдена.")
        return
    try:
        outcome, title = await set_chat_role(user_id, key)
    except Exception as exc:
        logging.warning("Could not confirm role change: %s", type(exc).__name__)
        await query.answer("Не удалось подтвердить изменение. Открой меню ролей и проверь.")
        return
    if outcome == "refused":
        await query.answer("Сейчас изменить роль нельзя. Открой меню позже.")
        return
    if outcome == "not_found":
        await query.answer("❌ Роль не найдена.")
        return
    if outcome == "invalid_prompt":
        await query.answer("❌ Выбранная роль содержит некорректный промпт.")
        return
    if outcome == "unchanged":
        await query.answer("Роль уже сброшена." if clear else "Эта роль уже выбрана.")
    elif key is None:
        await query.answer("🧹 Роль сброшена.")
        await role_conv_metrics.record_role_clear()
    else:
        await query.answer(f"✅ Роль '{title}' применена.")
        await role_conv_metrics.record_role_application(key)

    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode="hub")
    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_create_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    input_intent = begin_text_input_intent(query.from_user.id)
    await query.answer()
    if not await prepare_text_input(
        query.from_user.id, query.message, query.answer, context.user_data, input_intent=input_intent
    ):
        return
    begin_custom_role_creation(query.from_user.id)
    from app.state import get_user_state

    owner = get_user_state(query.from_user.id).interaction
    if owner is None:
        return
    bind_context_text_input(owner, context.user_data)
    token = owner.token
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_create_cancel:{token}")]])
    await query.edit_message_text(
        "📝 Опишите, какую роль хотите создать (1–2 предложения):",
        reply_markup=kb,
    )


async def role_create_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отмена создания кастомной роли — возврат в hub."""
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    from app.state import cancel_interaction, get_user_state

    await _settle_role_preview(user_id, query, "role_create_cancel")
    owner = get_user_state(user_id).interaction
    if owner is not None and owner.kind != "role":
        await query.answer("Запрос уже устарел.")
        return
    expected = (
        owner.token
        if owner is not None and owner.kind == "role"
        else (get_generated_role(user_id) or {}).get("_interaction_token")
    )
    if _callback_token(query, "role_create_cancel") != expected:
        await query.answer("Запрос уже устарел.")
        return
    clear_custom_role_state(user_id)
    await cancel_interaction(user_id)
    await query.answer("❌ Создание роли отменено")
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode="hub")
    if get_user_state(user_id).interaction is not None:
        return
    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_rename_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отмена переименования роли — возврат в hub."""
    query = await editable_callback(update)
    if query is None:
        return
    data = context.user_data
    if (
        data is None
        or pending_rename_id(data, "rename_role_id", query.message, cancel_token=callback_argument(query)) is None
    ):
        await query.answer("Запрос уже устарел.")
        return
    data.pop("rename_role_id", None)
    await query.answer("❌ Переименование отменено")
    user_id = query.from_user.id
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode="hub")
    await _edit_role_menu(query, text, parse_mode, reply_markup)


def _callback_token(query, prefix: str) -> str | None:
    data = getattr(query, "data", "") or ""
    return data.removeprefix(prefix + ":") if data.startswith(prefix + ":") else None


async def _settle_role_preview(user_id: int, query, prefix: str) -> None:
    """A click on this exact card confirms publication before its edit reply arrives."""
    from app.state import get_user_state

    owner = get_user_state(user_id).interaction
    if owner is None or owner.role_preview_delivery is None or _callback_token(query, prefix) != owner.token:
        return
    delivery = owner.role_preview_delivery
    message = query.message
    if (message.chat.id, message.message_id) == (delivery.chat_id, delivery.message_id):
        delivery.observed = True
        if not delivery.edit.done():
            delivery.edit.cancel()
        await delivery.settled.wait()


def _role_preview_owner(user_id: int, query, prefix: str):
    from app.state import begin_interaction, get_user_state

    state = get_user_state(user_id)
    role = get_generated_role(user_id)
    if not role or _callback_token(query, prefix) != role.get("_interaction_token"):
        return None
    owner = state.interaction
    if owner is not None:
        if owner.kind != "role" or owner.task is not None:
            return None
        if role.get("_interaction_token") and owner.token != role["_interaction_token"]:
            return None
    else:
        owner = begin_interaction(user_id, "role")
        if role.get("_interaction_token"):
            owner.token = role["_interaction_token"]
        owner.epoch = role.get("_memory_epoch")
    return owner


async def _answer_role_preview(user_id: int, query, prefix: str) -> bool:
    if _callback_token(query, prefix) is not None:
        await _settle_role_preview(user_id, query, prefix)
        if _role_preview_owner(user_id, query, prefix) is None:
            await query.answer("Запрос уже устарел. Создайте роль заново.")
            return False
    await query.answer()
    return True


async def _use_custom_role(update: Update, *, save: bool) -> None:
    from app.handlers.interaction_work import interaction_current, private_interaction
    from app.state import run_interaction

    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    if await reject_busy_interaction(user_id, query.answer):
        return
    prefix = "role_custom_save" if save else "role_custom_apply"
    if not await _answer_role_preview(user_id, query, prefix):
        return
    owner = _role_preview_owner(user_id, query, prefix)
    if owner is None:
        if _callback_token(query, prefix) is None:
            await query.edit_message_text("Запрос уже устарел. Создайте роль заново.")
        return
    role = get_generated_role(user_id)
    assert role is not None

    async def apply() -> None:
        try:
            chat_state = await get_user_chat(user_id)
            async with private_interaction(owner, chat_state) as allowed:
                if not allowed:
                    return
                prompt = role.get("prompt") or role.get("system_prompt") or ""
                if not await interaction_current(owner):
                    return
                chat_state.system_prompt = prompt
                applied = await update_user_chat(user_id, chat_state, expected_epoch=owner.epoch)
                if not await interaction_current(owner):
                    return
                if applied is False:
                    await query.edit_message_text("Не удалось применить роль: запрос устарел. Выберите роль заново.")
                    return
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎭 Меню ролей", callback_data="open_roles")]])
                text = f"✅ Роль '{role.get('title', 'Кастомная роль')}' применена."
                await query.edit_message_text(text, reply_markup=kb)
                if owner.current():
                    clear_custom_role_state(user_id)
        except Exception as exc:
            logging.error("Error applying custom role: %s", exc, exc_info=True)
            if await interaction_current(owner):
                await query.edit_message_text("❌ Ошибка сохранения роли. Попробуйте позже.")

    async def save_draft() -> None:
        from app.state import get_user_state

        snapshot = await get_user_chat(user_id, include_history=False) if owner.epoch is None else None
        attempted = False
        try:
            async with private_interaction(owner, snapshot) as allowed:
                if not allowed or owner.epoch is None:
                    return
                attempted = True
                try:
                    saved = await save_telegram_manual_role(
                        user_id,
                        role.get("title", "Моя роль"),
                        role.get("prompt") or role.get("system_prompt") or "",
                        expected_epoch=owner.epoch,
                    )
                except Exception as exc:
                    logging.warning("Generated role save unconfirmed: %s", type(exc).__name__)
                    saved = None
            if not owner.current() or (saved is not None and not await interaction_current(owner)):
                return
        finally:
            if attempted and owner.current():
                clear_custom_role_state(user_id)
        kb = None
        if saved:
            await role_conv_metrics.record_custom_role_creation()
            text = "💾 Роль сохранена и применена."
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎭 Меню ролей", callback_data="open_roles")]])
        elif saved is False:
            text = "Не удалось сохранить и применить роль: запрос устарел."
        else:
            text = "Не удалось подтвердить сохранение роли. Проверьте «Мои роли»."
        try:
            try:
                await _edit_role_menu(query, text, None, kb)
            except telegram.error.BadRequest:
                if get_user_state(user_id).interaction is None and isinstance(message := query.message, Message):
                    await message.reply_text(text, reply_markup=kb, do_quote=False)
        except telegram.error.TelegramError as exc:
            logging.warning("Generated role save notification unconfirmed: %s", type(exc).__name__)

    await run_interaction(owner, save_draft if save else apply)


async def role_custom_apply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _use_custom_role(update, save=False)


async def role_custom_save_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _use_custom_role(update, save=True)


async def role_custom_retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.msg_roles import generate_custom_role
    from app.state import begin_interaction, drain_interaction_tasks

    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    if await reject_busy_interaction(user_id, query.answer):
        return
    prefix = "role_custom_retry"
    if not await _answer_role_preview(user_id, query, prefix):
        return
    role = get_generated_role(user_id)
    token = _callback_token(query, prefix)
    if role is not None and _role_preview_owner(user_id, query, prefix) is None:
        if token is None:
            await query.edit_message_text("Запрос уже устарел. Создайте роль заново.")
        return
    if role is None and token is not None:
        return
    last_prompt = get_last_custom_role_prompt(user_id)
    if not last_prompt:
        await query.edit_message_text("❌ Нет предыдущего запроса для повтора.")
        return
    message = query.message
    if not isinstance(message, Message):
        return
    retry_owner = begin_interaction(user_id, "role")

    async def retry(preview_started: asyncio.Event | None = None) -> None:
        if retry_owner.current():
            await generate_custom_role(
                user_id,
                user_id,
                last_prompt,
                message.reply_text,
                get_chat=get_user_chat,
                preview_started=preview_started,
            )

    if token is None:
        await retry()
        return
    publishing = asyncio.Event()
    work = retry(publishing)
    task = context.application.create_task(work, update=update)

    def finished(_: asyncio.Task) -> None:
        work.close()
        publishing.set()

    task.add_done_callback(finished)
    try:
        await publishing.wait()
    except asyncio.CancelledError:
        task.cancel()
        try:
            await drain_interaction_tasks((task,))
        finally:
            if retry_owner.current():
                clear_custom_role_state(user_id)
        raise


async def role_delete_ask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    role_id = callback_integer(callback_argument(query))
    if role_id is None:
        return

    bg_text = "⚠️ *Удаление роли*\n\nВы уверены, что хотите удалить эту роль? Это действие нельзя отменить."
    kb = [
        [
            InlineKeyboardButton(
                "🗑️ Да, удалить навсегда",
                callback_data=f"role_delete_confirm:{role_id}",
            )
        ],
        [InlineKeyboardButton("❌ Отмена", callback_data=f"role_delete_cancel:{role_id}")],
    ]
    formatted, pm = TelegramFormatter.format_text(bg_text)
    await query.edit_message_text(formatted, parse_mode=pm, reply_markup=InlineKeyboardMarkup(kb))


async def role_delete_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    role_id = callback_integer(callback_argument(query))
    if role_id is None:
        return

    user_id = query.from_user.id
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(
        user_id, view_mode="role_details", role_key=f"user_role:{role_id}"
    )
    await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)


async def role_delete_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    if not await _is_authorized(user_id):
        await query.answer("❌ Нет доступа")
        return
    role_id = callback_integer(callback_argument(query))
    if role_id is None:
        await query.answer("❌ Ошибка удаления роли")
        return
    try:
        removed = await delete_telegram_role(role_id, user_id)
    except Exception as exc:
        logging.warning("Could not confirm Telegram role deletion: %s", type(exc).__name__)
        await query.answer("Не удалось подтвердить удаление. Откройте список ролей и проверьте.")
        return

    try:
        text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode="my_roles")
        await _edit_role_menu(query, text, parse_mode, reply_markup)
    except Exception as exc:
        # A failed redraw cannot undo or invalidate the committed deletion.
        logging.warning("Could not refresh Telegram role list: %s", type(exc).__name__)
    await query.answer("🗑️ Роль удалена." if removed else "Роль уже удалена или недоступна.")


async def role_detail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    user_id = query.from_user.id
    role_key = callback_argument(query)

    text, parse_mode, reply_markup = await menus.get_roles_menu_content(
        user_id, view_mode="role_details", role_key=role_key
    )

    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_view_prompt_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    role_key = callback_argument(query)
    user_id = query.from_user.id

    role_data = await get_role_data(role_key, user_id)
    prompt = role_data.get("prompt") if role_data else ""

    if prompt:
        from app.utils.keyboards import error_with_back_keyboard

        kb = error_with_back_keyboard(f"role_detail:{role_key}", "⬅️ Назад к роли")
        view_text = f"📝 *Полный промпт роли:*\n\n`{prompt}`"
        fmt_text, fmt_pm = TelegramFormatter.format_text(view_text)
        await query.edit_message_text(
            fmt_text,
            parse_mode=fmt_pm,
            reply_markup=kb,
        )
    else:
        from app.utils.keyboards import error_with_back_keyboard

        await query.edit_message_text(
            "❌ Не удалось найти промпт.",
            reply_markup=error_with_back_keyboard("open_roles", "🎭 Меню ролей"),
        )


async def role_edit_prompt_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shows the full prompt (copyable) + buttons for manual replace / AI enhance."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    role_key = callback_argument(query)
    user_id = query.from_user.id

    role_data = await get_role_data(role_key, user_id)
    if not role_data or not role_data.get("is_custom"):
        from app.utils.keyboards import error_with_back_keyboard

        await query.edit_message_text(
            "❌ Можно редактировать только кастомные роли.",
            reply_markup=error_with_back_keyboard("open_roles", "🎭 Меню ролей"),
        )
        return

    prompt = role_data.get("prompt", "")
    title = role_data.get("title", "")

    edit_text = (
        f"✏️ **Редактирование роли** «{title}»\n\n"
        f"📋 **Текущий промпт** (удерживайте для копирования):\n"
        f"`{prompt}`\n\n"
        f"Выберите способ редактирования:"
    )
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 Заменить вручную", callback_data=f"role_edit_manual:{role_key}")],
            [InlineKeyboardButton("✨ Улучшить через AI", callback_data=f"role_edit_ai:{role_key}")],
            [InlineKeyboardButton("↩️ Отмена", callback_data=f"role_detail:{role_key}")],
        ]
    )
    fmt_text, fmt_pm = TelegramFormatter.format_text(edit_text)
    await query.edit_message_text(fmt_text, parse_mode=fmt_pm, reply_markup=kb)


def _start_role_edit(user_id: int, data):
    from app.handlers.msg_roles import clear_role_edit_state
    from app.state import begin_interaction, get_user_state

    clear_role_edit_state(data)
    owner = begin_interaction(user_id, "role_edit")
    bind_context_text_input(owner, data)
    state = get_user_state(user_id)
    state.awaiting_custom_role_input = False
    state.awaiting_manual_role_title = False
    state.awaiting_manual_role_prompt = False
    if data is not None:
        data["role_edit_token"] = owner.token
    return owner


def _edit_callback_owner(user_id: int, query, data):
    from app.state import begin_interaction, get_user_state

    token = (data or {}).get("role_edit_token")
    parts = (getattr(query, "data", "") or "").split(":")
    supplied = parts[-1] if token and len(parts) > 1 else None
    if supplied != token:
        return None
    owner = get_user_state(user_id).interaction
    if owner is not None:
        if owner.kind != "role_edit" or owner.task is not None or (token and owner.token != token):
            return None
    elif token:
        return None
    else:
        owner = begin_interaction(user_id, "role_edit")
    return owner


def _edit_role_key(query, data) -> str:
    key = callback_argument(query)
    token = (data or {}).get("role_edit_token")
    if token and key.endswith(":" + token):
        key = key[: -(len(token) + 1)]
    return key


async def role_edit_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    role_key = callback_argument(query)
    kind, _, raw_id = role_key.partition(":")
    role_id = callback_integer(raw_id) if kind == "user_role" else None
    if role_id is None:
        await query.answer()
        return
    input_intent = begin_text_input_intent(user_id)
    await query.answer()
    if not await prepare_text_input(user_id, query.message, query.answer, context.user_data, input_intent=input_intent):
        return
    owner = _start_role_edit(user_id, context.user_data)
    if context.user_data is not None:
        context.user_data.update(edit_prompt_role_id=role_id, edit_prompt_role_key=role_key)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_edit_cancel:{role_key}:{owner.token}")]]
    )
    await query.edit_message_text("📝 Отправьте новый промпт для этой роли:", reply_markup=kb)


async def role_edit_ai_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    role_key = callback_argument(query)
    kind, _, raw_id = role_key.partition(":")
    role_id = callback_integer(raw_id) if kind == "user_role" else None
    if role_id is None:
        await query.answer()
        return
    input_intent = begin_text_input_intent(user_id)
    await query.answer()
    if not await prepare_text_input(user_id, query.message, query.answer, context.user_data, input_intent=input_intent):
        return
    owner = _start_role_edit(user_id, context.user_data)
    role_data = await get_role_data(role_key, user_id)
    if not owner.current():
        return
    if await reject_busy_interaction(user_id, query.answer):
        return
    if not role_data:
        await query.edit_message_text("❌ Роль не найдена.")
        return
    if context.user_data is not None:
        context.user_data.update(
            edit_prompt_ai_role_id=role_id,
            edit_prompt_ai_role_key=role_key,
            edit_prompt_ai_current=role_data.get("prompt", ""),
        )
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_edit_cancel:{role_key}:{owner.token}")]]
    )
    await query.edit_message_text(
        "✨ Опишите, что нужно изменить в промпте.\nНапример: «добавь правило всегда отвечать примерами» или «сделай тон более формальным».",
        reply_markup=kb,
    )


async def role_edit_ai_tweak_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    if await reject_busy_interaction(user_id, query.answer):
        return
    await query.answer()
    data = context.user_data
    if data is None:
        await query.edit_message_text("Запрос уже устарел.")
        return
    owner = _edit_callback_owner(user_id, query, data)
    if owner is None:
        await query.edit_message_text("Запрос уже устарел. Откройте редактирование роли заново.")
        return
    role_key = _edit_role_key(query, data)
    kind, _, raw_id = role_key.partition(":")
    role_id = callback_integer(raw_id) if kind == "user_role" else None
    if role_id is None or role_key != data.get("edit_prompt_ai_save_role_key"):
        await query.edit_message_text("Запрос уже устарел.")
        return
    preview = data.get("edit_prompt_ai_preview", "")
    owner = _start_role_edit(user_id, data)
    data.update(edit_prompt_role_id=role_id, edit_prompt_role_key=role_key)
    text = f"✨ **Улучшенный промпт** (скопируйте текст ниже):\n\n`{preview}`\n\n📝 Отправьте измененный текст промпта следующим сообщением."
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_edit_cancel:{role_key}:{owner.token}")]]
    )
    text, parse_mode = TelegramFormatter.format_text(text)
    await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=kb)


async def role_edit_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.msg_roles import clear_role_edit_state
    from app.state import cancel_interaction

    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    from app.state import get_user_state

    owner = get_user_state(user_id).interaction
    token = (context.user_data or {}).get("role_edit_token")
    if token and (owner is None or owner.token != token or not callback_argument(query).endswith(":" + token)):
        await query.answer("Запрос уже устарел.")
        return
    if not token and owner is not None:
        await query.answer("Запрос уже устарел.")
        return
    role_key = _edit_role_key(query, context.user_data)
    clear_role_edit_state(context.user_data)
    await cancel_interaction(user_id)
    await query.answer("❌ Редактирование отменено")
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(
        user_id, view_mode="role_details", role_key=role_key
    )
    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_edit_ai_save_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.interaction_work import interaction_current, private_interaction
    from app.handlers.msg_roles import clear_role_edit_state
    from app.state import run_interaction

    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    if await reject_busy_interaction(user_id, query.answer):
        return
    await query.answer()
    data = context.user_data
    owner = _edit_callback_owner(user_id, query, data)
    new_prompt = (data or {}).get("edit_prompt_ai_preview")
    role_id = (data or {}).get("edit_prompt_ai_save_role_id")
    role_key = (data or {}).get("edit_prompt_ai_save_role_key", f"user_role:{role_id}")
    old_prompt = (data or {}).get("edit_prompt_ai_current")
    if owner is None or not new_prompt or not role_id:
        await query.edit_message_text("Запрос уже устарел. Откройте редактирование роли заново.")
        return

    async def save() -> None:
        from app.repos.roles import get_custom_role_prompt, update_custom_role_prompt

        chat_state = await get_user_chat(user_id)
        async with private_interaction(owner, chat_state) as allowed:
            if not allowed:
                return
            source = await get_custom_role_prompt(role_id, user_id)
            if not await interaction_current(owner):
                return
            if source != old_prompt:
                await query.edit_message_text("Промпт роли уже изменился. Откройте редактирование заново.")
                return
            success = await update_custom_role_prompt(role_id, user_id, new_prompt)
            if not await interaction_current(owner):
                return
            if not success:
                await query.edit_message_text("❌ Не удалось обновить промпт.")
                return
            if old_prompt and chat_state.system_prompt == old_prompt:
                chat_state.system_prompt = new_prompt
                applied = await update_user_chat(user_id, chat_state, expected_epoch=owner.epoch)
                if not await interaction_current(owner):
                    return
                if applied is False:
                    await query.edit_message_text(
                        "Промпт роли обновлён. Не удалось применить его к текущему диалогу: запрос устарел. Выберите роль заново."
                    )
                    return
            text, parse_mode, reply_markup = await menus.get_roles_menu_content(
                user_id, chat_state, view_mode="role_details", role_key=role_key
            )
            if await interaction_current(owner):
                await query.edit_message_text(
                    f"✅ Промпт обновлён через AI!\n\n{text}", parse_mode=parse_mode, reply_markup=reply_markup
                )
                if owner.current():
                    clear_role_edit_state(data)

    await run_interaction(owner, save)


async def role_nav_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    user_id = query.from_user.id
    view_mode = callback_argument(query)

    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode=view_mode)

    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    view_mode, _, raw_page = callback_argument(query).partition(":")
    page = callback_integer(raw_page, minimum=0)
    if not view_mode or page is None:
        return
    user_id = query.from_user.id
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode=view_mode, page=page)

    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def open_roles_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Opens roles hub inline — no flooding."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    user_id = query.from_user.id
    if not await _is_authorized(user_id):
        return
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id)

    from_response = query.data == "open_roles:from_response"

    try:
        if from_response:
            if isinstance(message := query.message, Message):
                await message.reply_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except telegram.error.BadRequest:
        pass


async def role_create_manual_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start manual role creation — asks user for a title."""
    query = await editable_callback(update)
    if query is None:
        return
    input_intent = begin_text_input_intent(query.from_user.id)
    await query.answer()
    user_id = query.from_user.id
    if not await prepare_text_input(user_id, query.message, query.answer, context.user_data, input_intent=input_intent):
        return
    from app.state import begin_manual_role_creation

    begin_manual_role_creation(user_id)
    from app.state import get_user_state

    owner = get_user_state(user_id).interaction
    if owner is None:
        return
    bind_context_text_input(owner, context.user_data)
    token = owner.token
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Отмена", callback_data=f"role_manual_cancel:{token}")]])
    create_text = "📝 **Создание роли вручную**\n\nВведите **название** для новой роли (1 строка):"
    fmt_text, fmt_pm = TelegramFormatter.format_text(create_text)
    await query.edit_message_text(
        fmt_text,
        parse_mode=fmt_pm,
        reply_markup=kb,
    )


async def role_manual_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel manual role creation — return to roles hub."""
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    from app.state import get_user_state

    owner = get_user_state(user_id).interaction
    expected = owner.token if owner is not None and owner.kind == "manual_role" else None
    if (owner is not None and owner.kind != "manual_role") or _callback_token(query, "role_manual_cancel") != expected:
        await query.answer("Запрос уже устарел.")
        return
    from app.state import cancel_interaction, clear_manual_role_state

    clear_manual_role_state(user_id)
    await cancel_interaction(user_id)
    await query.answer("↩️ Создание роли отменено")
    text, parse_mode, reply_markup = await menus.get_roles_menu_content(user_id, view_mode="hub")
    if get_user_state(user_id).interaction is not None:
        return
    await _edit_role_menu(query, text, parse_mode, reply_markup)


async def role_manual_save_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.interaction_work import interaction_current, private_interaction
    from app.repos.chats import ensure_chat_generation, get_ordinary_preferences_row
    from app.state import (
        begin_interaction,
        clear_manual_role_state,
        get_manual_role_prompt,
        get_manual_role_title,
        get_user_state,
        run_interaction,
    )

    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id
    await ensure_state_loaded(user_id)
    if await reject_busy_interaction(user_id, query.answer):
        return
    state = get_user_state(user_id)
    owner = state.interaction
    supplied = _callback_token(query, "role_manual_save")
    expected = owner.token if owner is not None and owner.kind == "manual_role" else None
    if supplied != expected or (owner is not None and (owner.kind != "manual_role" or owner.task is not None)):
        await query.answer("Запрос уже устарел.")
        return
    await query.answer()
    if state.interaction is not owner or (owner is not None and owner.task is not None):
        # Cancellation, replacement or another confirmed click won while Telegram acknowledged this button.
        return
    title = get_manual_role_title(user_id)
    prompt_text = get_manual_role_prompt(user_id)
    if not title or not prompt_text:
        await query.edit_message_text("⚠️ Данные роли не найдены. Пожалуйста, создайте роль заново.")
        return
    if owner is None:
        owner = begin_interaction(user_id, "manual_role")

    async def receipt(text, *, parse_mode=None, reply_markup=None):
        try:
            await _edit_role_menu(query, text, parse_mode, reply_markup)
        except telegram.error.BadRequest:
            # Only an explicitly rejected edit warrants a second delivery, never a second database write.
            if state.interaction is None and isinstance(message := query.message, Message):
                await message.reply_text(text, parse_mode=parse_mode, reply_markup=reply_markup, do_quote=False)

    async def save() -> None:
        try:
            if owner.epoch is None:
                row = await get_ordinary_preferences_row(user_id)
                if row is None or not owner.current():
                    return
                owner.epoch = await ensure_chat_generation(user_id, expected_epoch=row.epoch)
            if owner.epoch is None or not owner.current():
                return
            async with private_interaction(owner) as allowed:
                if not allowed:
                    return
                saved = await save_telegram_manual_role(user_id, title, prompt_text, expected_epoch=owner.epoch)
                visible = await interaction_current(owner)
                if owner.current():
                    # This exact preview cannot be replayed, even if the confirmation card fails to render.
                    clear_manual_role_state(user_id)
                if not visible:
                    return
                if not saved:
                    await receipt("Не удалось сохранить и применить роль: запрос устарел.")
                    return
                await role_conv_metrics.record_custom_role_creation()
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎭 Меню ролей", callback_data="open_roles")]])
                text, parse_mode = TelegramFormatter.format_text(f"💾 Роль **{title}** сохранена и применена!")
                await receipt(text, parse_mode=parse_mode, reply_markup=kb)
        except Exception as exc:
            logging.warning("Could not confirm manual role or display its receipt: %s", type(exc).__name__)
            if owner.current():
                clear_manual_role_state(user_id)
                await receipt("Не удалось подтвердить сохранение роли. Проверьте «Мои роли».")

    await run_interaction(owner, save)
