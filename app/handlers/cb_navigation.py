"""
Callback handlers — navigation and menus.

Handles new_topic, new_chat, model_menu, deep_dive, help,
help_topic, open_documents, open_conversations, toggle_search callbacks.
"""

__all__ = [
    "deep_dive_callback",
    "help_callback",
    "help_topic_callback",
    "model_menu_callback",
    "new_chat_callback",
    "new_topic_callback",
    "open_conversations_callback",
    "open_documents_callback",
    "toggle_search_callback",
    "settings_thinking_callback",
    "toggle_ltm_callback",
]

import contextlib

import telegram
from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app import state
from app.bot_commands import (
    build_help_overview_rows,
    language_from_telegram,
    render_help_overview,
    render_help_topic,
)
from app.handlers import menus
from app.handlers.callback_input import callback_argument, editable_callback
from app.handlers.callbacks import _BUSY_TOAST, _is_user_busy
from app.handlers.tarot_chat import leave_tarot_for_chat
from app.i18n import t
from app.repos.chat_reset import reset_active_topic
from app.repos.chats import (
    get_chat_settings,
    get_thinking_settings,
    get_user_chat,
    set_ltm_enabled,
    toggle_search_preference,
    update_user_chat,
)
from app.utils.formatting import TelegramFormatter


def _lang(update: Update) -> str:
    """Detect UI language from Telegram language_code with ru fallback."""
    return language_from_telegram(getattr(update.effective_user, "language_code", None))


def _help_lang(update: Update, context: ContextTypes.DEFAULT_TYPE, explicit: str | None = None) -> str:
    """Resolve help language once and retain it throughout callback navigation."""
    user_data = context.user_data
    if explicit in {"ru", "en"}:
        lang = explicit
    else:
        saved = user_data.get("help_lang") if user_data is not None else None
        lang = saved if saved in {"ru", "en"} else _lang(update)
    if user_data is not None:
        user_data["help_lang"] = lang
    return lang


async def _reset_chat_context(user_id: int, *, clear_research_thread: bool = True) -> bool | None:
    async with state.get_user_lock(user_id):
        saved = await reset_active_topic(
            user_id, research="disable_clear_thread" if clear_research_thread else "disable_keep_thread"
        )
        if saved:
            state.clear_retry_request(user_id)
        return saved


async def _report_chat_write_rejected(
    query: CallbackQuery, lang: str, *, acknowledged: bool = False, unconfirmed_reset: bool = False
) -> None:
    text = t("chat.reset_unconfirmed" if unconfirmed_reset else "chat.save_failed", lang)
    if acknowledged and isinstance(query.message, Message):
        await query.message.reply_text(text)
    else:
        await query.answer(text, show_alert=True)


async def deep_dive_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles callbacks from deep dive mode buttons."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    action = callback_argument(query)
    user_id = query.from_user.id
    message = query.message

    if action == "new_topic" and _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    if action == "new_topic":
        saved = await _reset_chat_context(user_id, clear_research_thread=False)
        if not saved:
            await _report_chat_write_rejected(query, _lang(update), acknowledged=True, unconfirmed_reset=saved is None)
            return
        if isinstance(message, Message):
            await message.reply_text(t("chat.new_topic", _lang(update)))
        await query.edit_message_reply_markup(reply_markup=None)

    elif action == "exit_search":
        chat_state = await get_user_chat(user_id)
        chat_state.is_deep_dive = False
        if not await update_user_chat(user_id, chat_state):
            await _report_chat_write_rejected(query, _lang(update), acknowledged=True)
            return
        await query.answer(t("chat.research_ended", _lang(update)))
        await query.edit_message_reply_markup(reply_markup=None)
        if isinstance(message, Message):
            await message.reply_text(t("chat.returned_to_chat", _lang(update)))

    elif action == "deeper_dive":
        await query.edit_message_reply_markup(reply_markup=None)
        text = t("chat.deeper_dive", _lang(update))
        formatted_text, parse_mode = TelegramFormatter.format_text(text)
        if isinstance(message, Message):
            await message.reply_text(formatted_text, parse_mode=parse_mode)


async def new_topic_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the 'new_topic' button press, clearing the chat context."""
    query = await editable_callback(update)
    if query is None:
        return
    lang = _lang(update)
    await query.answer("...")

    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    saved = await _reset_chat_context(user_id)
    if not saved:
        await _report_chat_write_rejected(query, lang, acknowledged=True, unconfirmed_reset=saved is None)
        return
    await leave_tarot_for_chat(user_id, query.message)

    await query.edit_message_reply_markup(reply_markup=None)

    if isinstance(message := query.message, Message):
        await message.reply_text(t("chat.new_topic", lang))


async def new_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline new chat — edits current message, no flooding."""
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    saved = await _reset_chat_context(user_id)
    if not saved:
        await _report_chat_write_rejected(query, _lang(update), unconfirmed_reset=saved is None)
        return
    await leave_tarot_for_chat(user_id, query.message)

    lang = _lang(update)
    text = t("chat.new_started", lang)
    formatted_text, parse_mode = TelegramFormatter.format_text(text)
    keyboard = [
        [
            InlineKeyboardButton(t("chat.start_with_role", lang), callback_data="open_roles"),
            InlineKeyboardButton(t("chat.change_model", lang), callback_data="model_menu"),
        ]
    ]
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(
            formatted_text,
            parse_mode=parse_mode,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    await query.answer(t("chat.new_cleared_toast", lang))


async def model_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline model menu — edits current message, no flooding."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    user_id = query.from_user.id
    chat_state = await get_chat_settings(user_id)
    formatted_text, parse_mode, reply_markup = menus.get_model_menu_content(chat_state, context)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)


async def help_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Categorized help with sub-topic buttons — no flooding."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()

    data = str(query.data or "")
    explicit_lang = data.partition(":")[2] or None
    lang = _help_lang(update, context, explicit_lang)
    keyboard = build_help_overview_rows(lang)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(
            render_help_overview(lang),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )


async def help_topic_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shows a specific help topic with back-to-help button."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    parts = str(query.data or "").split(":")
    if len(parts) >= 3 and parts[1] in {"ru", "en"}:
        lang = _help_lang(update, context, parts[1])
        topic = parts[2]
    else:
        lang = _help_lang(update, context)
        topic = parts[1] if len(parts) >= 2 else ""
    keyboard = [
        [InlineKeyboardButton(t("help.back_to_help", lang), callback_data=f"help:{lang}")],
    ]
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(
            render_help_topic(topic, lang),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )


async def open_documents_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Opens documents menu from start menu button."""
    from app.handlers.msg_document import clear_pending_document_upload

    query = await editable_callback(update)
    if query is None:
        return
    clear_pending_document_upload(context)
    await query.answer()
    user_id = query.from_user.id
    formatted_text, parse_mode, reply_markup = await menus.get_documents_menu_content(user_id)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)


async def open_conversations_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Opens conversations menu from start menu button."""
    query = await editable_callback(update)
    if query is None:
        return
    await query.answer()
    user_id = query.from_user.id
    text, parse_mode, reply_markup = await menus.get_conversations_menu_content(user_id)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)


async def toggle_search_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    chat_state = await toggle_search_preference(user_id, menu=True)
    if chat_state is None:
        await query.answer(t("search.unconfirmed", _lang(update)), show_alert=True)
        return

    formatted_text, parse_mode, reply_markup = await menus.get_start_menu_content(chat_state)

    await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)

    status_key = "search.on" if chat_state.search_enabled else "search.off"
    await query.answer(f"{t('menu.search_toggle', _lang(update))} {t(status_key, _lang(update))}")


async def settings_thinking_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    chat_state = await get_thinking_settings(user_id, menu=True)
    if menus.openai_reasoning_readonly(chat_state):
        lang = _lang(update)
        formatted_text, parse_mode, keyboard = _build_settings_view(chat_state, lang)
        with contextlib.suppress(telegram.error.BadRequest):
            await query.edit_message_text(formatted_text, parse_mode=parse_mode, reply_markup=keyboard)
        await query.answer(
            "OpenAI reasoning is set by the administrator."
            if lang == "en"
            else "Мышление OpenAI задаётся администратором."
        )
        return
    cycle = [None, "off", "low", "medium", "high"]
    try:
        idx = cycle.index(chat_state.thinking_level)
    except ValueError:
        idx = 0
    next_level = cycle[(idx + 1) % len(cycle)]

    from app.repos.chats import update_thinking_level

    if not await update_thinking_level(user_id, next_level, observed=chat_state):
        await query.answer(t("thinking.save_unconfirmed", _lang(update)), show_alert=True)
        return
    chat_state.thinking_level = next_level

    from app.handlers.commands import _thinking_display

    lang = _lang(update)
    formatted_text, parse_mode, keyboard = _build_settings_view(chat_state, lang)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(
            formatted_text,
            parse_mode=parse_mode,
            reply_markup=keyboard,
        )
    thinking_str = _thinking_display(chat_state, lang)
    if any(menus.get_admin_reasoning_effort(process) is not None for process in ("chat", "search")):
        await query.answer(
            "Preference saved. Current levels are set by the administrator."
            if lang == "en"
            else "Предпочтение сохранено. Текущие уровни заданы администратором."
        )
    else:
        await query.answer(f"{t('settings.thinking', lang)} {thinking_str}")


async def toggle_ltm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle long-term memory on/off from /settings inline keyboard."""
    query = await editable_callback(update)
    if query is None:
        return
    user_id = query.from_user.id

    if _is_user_busy(user_id):
        await query.answer(_BUSY_TOAST, show_alert=True)
        return

    chat_state = await get_user_chat(user_id)
    chat_state.ltm_enabled = not chat_state.ltm_enabled
    chat_state.memory_epoch = await set_ltm_enabled(user_id, chat_state.ltm_enabled)
    from app.state import clear_retry_request

    clear_retry_request(user_id)

    lang = _lang(update)
    formatted_text, parse_mode, keyboard = _build_settings_view(chat_state, lang)
    with contextlib.suppress(telegram.error.BadRequest):
        await query.edit_message_text(
            formatted_text,
            parse_mode=parse_mode,
            reply_markup=keyboard,
        )
    ltm_key = "settings.enabled" if chat_state.ltm_enabled else "settings.disabled"
    await query.answer(f"{t('settings.ltm_label', lang)} {t(ltm_key, lang)}")


def _build_settings_view(chat_state, lang: str):
    """Build settings menu text and keyboard (shared by thinking + ltm toggles)."""
    from app.handlers.commands import _thinking_display

    model_name = menus.effective_chat_model(chat_state) or t("settings.default_model", lang)
    thinking_str = _thinking_display(chat_state, lang)
    search_str = (
        t("settings.search_enabled", lang) if chat_state.search_enabled else t("settings.search_disabled", lang)
    )

    role = chat_state.system_prompt
    if role and len(role) > 60:
        role = role[:60] + "…"
    elif not role:
        role = t("settings.default_role", lang)

    ltm_str = t("settings.enabled", lang) if chat_state.ltm_enabled else t("settings.disabled", lang)

    text = (
        f"{t('settings.title', lang)}\n\n"
        f"{t('settings.model', lang)} `{model_name}`\n"
        f"{t('settings.thinking', lang)} {thinking_str}\n"
        f"{t('settings.search', lang)} {search_str}\n"
        f"{t('settings.role_label', lang)} {role}\n"
        f"{t('settings.ltm_label', lang)} {ltm_str}\n"
    )

    formatted_text, parse_mode = TelegramFormatter.format_text(text)
    ltm_btn_label = (
        f"📚 {'On' if chat_state.ltm_enabled else 'Off'}"
        if lang == "en"
        else f"📚 {'Вкл' if chat_state.ltm_enabled else 'Выкл'}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t("settings.btn_change_model", lang), callback_data="model_menu"),
                *(
                    []
                    if menus.openai_reasoning_readonly(chat_state)
                    else [InlineKeyboardButton(t("settings.btn_thinking", lang), callback_data="settings_thinking")]
                ),
            ],
            [
                InlineKeyboardButton(t("settings.btn_search", lang), callback_data="toggle_search"),
                InlineKeyboardButton(t("settings.btn_roles", lang), callback_data="open_roles"),
            ],
            [
                InlineKeyboardButton(ltm_btn_label, callback_data="toggle_ltm"),
            ],
        ]
    )
    return formatted_text, parse_mode, keyboard
