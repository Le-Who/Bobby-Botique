"""
Callback handlers — model selection.

Handles model:* and switch_model:* callback buttons.
"""

__all__ = ["model_button_callback", "switch_model_callback"]

import logging

import telegram
from telegram import Update
from telegram.ext import ContextTypes

from app import state
from app.config import get_model_hash, get_openrouter_keys, settings
from app.handlers import menus
from app.handlers.callback_input import editable_callback
from app.handlers.callbacks import _BUSY_TOAST, _is_user_busy
from app.handlers.tarot_chat import leave_tarot_for_chat
from app.repos.chats import OrdinaryPreferencesRow, get_ordinary_preferences_row, update_ordinary_preferences


async def _save_model_choice(query: telegram.CallbackQuery, model_name: str) -> OrdinaryPreferencesRow | None:
    user_id = query.from_user.id
    async with state.get_user_lock(user_id):
        await state.cancel_interaction(user_id)
        row = await get_ordinary_preferences_row(user_id)
        if row is None or not await update_ordinary_preferences(row, {"model": model_name}):
            await query.answer("❌ Не удалось сохранить модель. Попробуйте снова.", show_alert=True)
            return None
        row.model = model_name
    await leave_tarot_for_chat(user_id, query.message)
    return row


def _display_name(model_name: str) -> str:
    if model_name.startswith("opencode-go/"):
        return model_name.replace("opencode-go/", "").replace("-", " ").title()
    if "/" in model_name:
        return model_name.split("/")[-1].replace("_", " ").replace("-", " ").title()
    return model_name


async def model_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    data = query.data
    if not isinstance(data, str) or data == "model_none":
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return
    if menus.get_admin_selected_chat_model():
        await query.answer("Модель выбрана администратором для всех пользователей.", show_alert=True)
        return

    model_name: str | None = None
    if data.startswith("model:"):
        try:
            parts = data.split(":")
            model_index = int(parts[1])
            expected_hash = parts[2] if len(parts) > 2 else None

            current_models = menus.get_visible_model_list(settings, get_openrouter_keys())
            user_data = getattr(context, "user_data", None)
            stored_models = user_data.get("model_list") if user_data else None
            all_models = stored_models if isinstance(stored_models, list) else current_models

            if 0 <= model_index < len(all_models):
                model_name = all_models[model_index]

                if expected_hash:
                    actual_hash = get_model_hash(model_name)
                    if actual_hash != expected_hash:
                        from app.utils.keyboards import error_with_back_keyboard

                        await query.edit_message_text(
                            "⚠️ Список моделей обновился. Пожалуйста, выберите модель заново.",
                            reply_markup=error_with_back_keyboard("model_menu", "🧠 Выбрать модель"),
                        )
                        return
                if model_name not in current_models:
                    from app.utils.keyboards import error_with_back_keyboard

                    await query.edit_message_text(
                        "⚠️ Эта модель больше недоступна. Пожалуйста, выберите модель заново.",
                        reply_markup=error_with_back_keyboard("model_menu", "🧠 Выбрать модель"),
                    )
                    return
            else:
                from app.utils.keyboards import error_with_back_keyboard

                await query.edit_message_text(
                    "❌ Ошибка: неверный индекс модели.",
                    reply_markup=error_with_back_keyboard("model_menu", "🧠 Выбрать модель"),
                )
                return
        except (ValueError, IndexError) as e:
            from app.utils.keyboards import error_with_back_keyboard

            await query.edit_message_text(
                "❌ Ошибка: неверный формат callback_data.",
                reply_markup=error_with_back_keyboard("model_menu", "🧠 Выбрать модель"),
            )
            logging.error("Error parsing model callback: %s, data: %s", e, query.data)
            return
    else:
        model_name = data.split("_", 1)[1] if "_" in data else None
        if not model_name:
            from app.utils.keyboards import error_with_back_keyboard

            await query.edit_message_text(
                "❌ Ошибка: неверный формат callback_data.",
                reply_markup=error_with_back_keyboard("model_menu", "🧠 Выбрать модель"),
            )
            return
    saved = await _save_model_choice(query, model_name)
    if saved is None:
        return

    formatted_text, parse_mode, reply_markup = menus.get_model_menu_content(saved, context)

    try:
        await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)
    except telegram.error.BadRequest as e:
        if "Message is not modified" in str(e):
            pass
        else:
            raise e
    await query.answer(f"✅ Модель изменена на {_display_name(model_name)}")


async def switch_model_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle model switch from smart suggestion hint."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return
    if menus.get_admin_selected_chat_model():
        await query.answer("Модель выбрана администратором для всех пользователей.", show_alert=True)
        return

    model_name = (query.data or "").split(":", 1)[1] if ":" in (query.data or "") else None
    if not model_name:
        return

    all_models = menus.get_visible_model_list(settings, get_openrouter_keys())

    if model_name not in all_models:
        await query.edit_message_text("⚠️ Эта модель больше недоступна.")
        return

    if await _save_model_choice(query, model_name) is None:
        return

    await query.edit_message_text(f"✅ Модель переключена на **{_display_name(model_name)}**")
