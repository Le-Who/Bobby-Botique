"""
AI Agent — thin re-export facade.

This module delegates to domain-specific sub-modules while maintaining
backward compatibility for all existing ``from app.handlers.agent import X``
call-sites.

Sub-modules:
    ai_core      — shared infrastructure (error handling, key resolution)
    ai_search    — QnA, research agent, complex search
    ai_chat      — regular conversational chat
    ai_document  — document question answering
    ai_photo     — photo analysis, media groups
"""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app.adapters.concurrency import heavy_request_semaphore, ultra_heavy_semaphore
from app.handlers.ai_chat import _handle_regular_chat  # noqa: F401
from app.handlers.ai_core import (  # noqa: F401
    _get_ai_response,
    _get_ai_response_with_routing,
    _increment_key_usage,
    _resolve_ai_request,
    handle_ai_response_error,
)
from app.handlers.ai_document import _handle_document_question  # noqa: F401
from app.handlers.ai_photo import (  # noqa: F401
    _download_images_concurrently,
    _handle_complex_media_group_search,
    _handle_media_group_photos,
    _handle_photo,
    process_media_group_request,
)
from app.handlers.ai_search import (  # noqa: F401
    _handle_complex_agent_search,
    _handle_qna_search,
    _handle_research_agent,
)
from app.handlers.chat_audience import shared_audience, shared_reply_parts, state_for_turn
from app.repos.chats import get_user_chat
from app.response_delivery.renderer import TelegramFloodWait
from app.utils.heartbeat import retire_heartbeat, stop_heartbeat


async def process_long_request(
    placeholder_message: Message,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text_override: str | None = None,
    *,
    reply_with_voice: bool = False,
    forwarded_photos: tuple[Message, ...] | None = None,
) -> None:
    try:
        user = update.effective_user
        if user is None:
            return
        user_id = user.id
        effective_msg = update.effective_message
        is_photo = bool(effective_msg.photo) if effective_msg else False
        _inplace_override = context.user_data.get("_edited_text_override") if context.user_data else None
        if text_override is not None:
            text = text_override
        elif _inplace_override is not None and shared_audience(effective_msg, user_id) is None:
            text = _inplace_override
        elif effective_msg:
            text = effective_msg.text or effective_msg.caption or ""
        else:
            text = ""

        ordinary_text = not is_photo and not forwarded_photos and not text.startswith("?")
        if ordinary_text:
            chat_state = await state_for_turn(user_id, effective_msg, get_user_chat)
        elif (
            not is_photo
            and forwarded_photos is None
            and text.startswith("?")
            and not text.startswith("??")
            and update.message is not None
            and getattr(update.message, "forward_origin", ...) is None
            and text == update.message.text
        ):
            chat_state = await get_user_chat(user_id, include_history=False)
        else:
            chat_state = await get_user_chat(user_id)

        is_ultra_heavy = (
            text.startswith(("?", "??"))
            or (is_photo and text.startswith(("?", "??")))
            or (not is_photo and chat_state.search_enabled)
            or chat_state.is_deep_dive
        )
        semaphore = ultra_heavy_semaphore if is_ultra_heavy else heavy_request_semaphore

        async with semaphore:
            if forwarded_photos:
                await process_media_group_request(
                    placeholder_message,
                    update,
                    context,
                    list(forwarded_photos),
                    caption=text,
                )
                return

            if is_photo and (text.startswith(("?", "??"))):
                keyboard = [
                    [InlineKeyboardButton("🖼️ Только описать фото", callback_data="complex:vision_only")],
                    [InlineKeyboardButton("🔎 Выполнить сложный поиск", callback_data="complex:confirm")],
                    [InlineKeyboardButton("❌ Отмена", callback_data="complex:cancel")],
                ]

                if not hasattr(context, "user_data"):
                    context.user_data = {}
                if context.user_data is not None:
                    context.user_data["original_message"] = update.message

                try:
                    stop_heartbeat(placeholder_message.message_id)
                    await placeholder_message.edit_text(
                        "Обнаружен сложный запрос (изображение + поиск). Это потребует нескольких шагов и потратит больше времени. Что вы хотите сделать?",
                        reply_markup=InlineKeyboardMarkup(keyboard),
                    )
                except Exception as edit_error:
                    logging.error("Could not edit placeholder message: %s", edit_error)
                    await context.bot.send_message(
                        chat_id=placeholder_message.chat_id,
                        text="Обнаружен сложный запрос (изображение + поиск). Это потребует нескольких шагов и потратит больше времени. Что вы хотите сделать?",
                        reply_markup=InlineKeyboardMarkup(keyboard),
                    )
                return

            if is_photo and effective_msg:
                direct_photo = (
                    update.message is effective_msg
                    and forwarded_photos is None
                    and _inplace_override is None
                    and not (effective_msg.caption or "").startswith("?")
                    and getattr(effective_msg, "forward_origin", ...) is None
                    and getattr(effective_msg, "media_group_id", ...) is None
                    and shared_audience(effective_msg, user_id) is None
                )
                await _handle_photo(placeholder_message, effective_msg, chat_state, direct_photo=direct_photo)
                return

            if text.startswith("??"):
                await _handle_research_agent(
                    placeholder_message,
                    user_id,
                    text[2:].strip(),
                    chat_state,
                )
            elif text.startswith("?"):
                await _handle_qna_search(
                    placeholder_message,
                    text[1:].strip(),
                    chat_state,
                    user_id=user_id,
                )
            elif chat_state.search_enabled:  # noqa: SIM114
                await _handle_research_agent(placeholder_message, user_id, text, chat_state)
            elif chat_state.is_deep_dive:
                await _handle_research_agent(placeholder_message, user_id, text, chat_state)
            else:
                await _handle_regular_chat(
                    placeholder_message,
                    user_id,
                    text,
                    chat_state,
                    reply_with_voice=reply_with_voice,
                    user_parts=shared_reply_parts(effective_msg, user_id, text),
                    is_forward_batch=forwarded_photos is not None,
                )

    except Exception as e:
        from app.utils.metrics_middleware import mark_operation_failed

        mark_operation_failed()
        logging.error("Error in background task dispatcher: %s", e, exc_info=True)
        try:
            from app.errors import build_retry_and_roles_keyboard, user_friendly_error

            await retire_heartbeat(
                placeholder_message.message_id,
                chat_id=getattr(placeholder_message, "chat_id", None),
            )
            if not isinstance(e, TelegramFloodWait):
                await placeholder_message.edit_text(
                    user_friendly_error(e), reply_markup=build_retry_and_roles_keyboard()
                )
        except Exception as inner_e:
            logging.error("Could not edit placeholder message: %s", inner_e)
