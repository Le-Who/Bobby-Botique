"""
Tarot interactive mode chat handler.
Routes messages to Gemini using Tarot session context.
"""

import logging
import re
import time
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from telegram import (
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MaybeInaccessibleMessage,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatType
from telegram.ext import ContextTypes
from telegram.ext.filters import MessageFilter

from app.handlers.inline import _build_tarot_system_prompt
from app.i18n import t
from app.providers.router import get_provider_router
from app.state import clear_tarot_session, ensure_state_loaded, get_tarot_session, is_in_tarot_mode, set_tarot_session
from app.tarot import SpreadType, draw_cards
from app.utils.decorators import authorized_only, safe_handler
from app.utils.formatting import TelegramFormatter
from app.utils.text_format import split_text_safe

TAROT_END_SESSION_TEXT = "🛑 Завершить сеанс Таро"
TAROT_COMPATIBILITY_QUESTION_TEXT = "🔮 Сделать расклад на совместимость"
DEFAULT_TAROT_IDLE_CONFIRM_AFTER_SECONDS = 24 * 60 * 60
_TAROT_END_SESSION_RE = re.compile(
    r"^\s*(?:🛑\s*)?завершить\s+сеанс\s+таро\s*$",
    re.IGNORECASE,
)


def is_tarot_end_session_text(text: str | None) -> bool:
    return bool(text and _TAROT_END_SESSION_RE.match(text))


def get_tarot_idle_confirm_after_seconds() -> int:
    try:
        from app.config import settings

        value = getattr(settings, "TAROT_IDLE_CONFIRM_AFTER_SECONDS", DEFAULT_TAROT_IDLE_CONFIRM_AFTER_SECONDS)
    except Exception:
        value = DEFAULT_TAROT_IDLE_CONFIRM_AFTER_SECONDS
    try:
        return max(0, int(value))
    except TypeError, ValueError:
        return DEFAULT_TAROT_IDLE_CONFIRM_AFTER_SECONDS


def _is_tarot_session_idle(session: dict) -> bool:
    last_activity_at = session.get("last_activity_at")
    if not last_activity_at:
        return True
    return (time.time() - float(last_activity_at)) >= get_tarot_idle_confirm_after_seconds()


def owns_tarot_chat(chat: Chat | None, user_id: int) -> bool:
    """The Tarot command opens a personal chat, not every room the person is in."""
    return getattr(chat, "type", None) == ChatType.PRIVATE and getattr(chat, "id", None) == user_id


class IsTarotMode(MessageFilter):
    def filter(self, message) -> bool:
        if not message or not message.from_user:
            return False
        return owns_tarot_chat(message.chat, message.from_user.id) and is_in_tarot_mode(message.from_user.id)


class IsTarotEndSession(MessageFilter):
    inventory_pattern = _TAROT_END_SESSION_RE
    inventory_aliases = (TAROT_END_SESSION_TEXT,)

    def filter(self, message) -> bool:
        return bool(
            message
            and message.from_user
            and owns_tarot_chat(message.chat, message.from_user.id)
            and is_tarot_end_session_text(message.text)
        )


is_tarot_mode_filter = IsTarotMode()
is_tarot_end_session_filter = IsTarotEndSession()


async def _finish_tarot_session(update: Update, user_id: int) -> None:
    from app.state import cancel_interaction

    await ensure_state_loaded(user_id)
    clear_tarot_session(user_id)
    await cancel_interaction(user_id)
    if message := update.message:
        await message.reply_text(
            "Сеанс Таро завершен. Возвращаюсь в обычный режим.", reply_markup=ReplyKeyboardRemove()
        )


async def leave_tarot_for_chat(
    user_id: int, message: MaybeInaccessibleMessage | None, *, input_intent: object | None = None
) -> bool:
    """Return whether the ordinary-chat transition ended a persisted Tarot session."""
    await ensure_state_loaded(user_id)
    from app.state import get_user_state

    if input_intent is not None and get_user_state(user_id).text_input_intent is not input_intent:
        return False
    if not is_in_tarot_mode(user_id) and get_tarot_session(user_id) is None:
        return False
    from app.state import cancel_interaction

    clear_tarot_session(user_id)
    await cancel_interaction(user_id, input_intent=input_intent)
    if input_intent is not None and get_user_state(user_id).text_input_intent is not input_intent:
        return False
    reply_text = getattr(message, "reply_text", None)
    if reply_text is not None:
        await reply_text("Сеанс Таро завершен. Возвращаюсь в обычный режим.", reply_markup=ReplyKeyboardRemove())
    return True


async def _send_idle_route_choice(message: Message, user_id: int, session: dict, text: str) -> None:
    session = deepcopy(session)
    session["pending_idle_text"] = text
    session["pending_idle_token"] = uuid4().hex[:16]
    set_tarot_session(user_id, session)

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Продолжить сеанс Таро", callback_data=f"tarot_idle:continue:{session['pending_idle_token']}"
                )
            ],
            [
                InlineKeyboardButton(
                    "Отправить как обычный запрос", callback_data=f"tarot_idle:llm:{session['pending_idle_token']}"
                )
            ],
        ]
    )
    prompt = (
        "Сеанс Таро всё ещё активен, но прошло много времени с последнего сообщения.\n\nКак обработать ваш новый текст?"
    )
    await message.reply_text(prompt, reply_markup=keyboard)


@authorized_only
@safe_handler("Произошла ошибка при завершении таро-сеанса")
async def handle_tarot_end_session_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if (user := update.effective_user) and owns_tarot_chat(update.effective_chat, user.id):
        await _finish_tarot_session(update, user.id)


@authorized_only
@safe_handler("Произошла ошибка при обработке таро-запроса")
async def handle_tarot_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.interaction_work import interaction_current, private_interaction, reject_busy_interaction
    from app.state import begin_interaction, cancel_interaction, get_user_state, run_interaction

    message = update.message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or not message.text or user is None or chat is None or not owns_tarot_chat(chat, user.id):
        return
    user_id = user.id
    await ensure_state_loaded(user_id)
    text = message.text
    chat_id = chat.id
    if is_tarot_end_session_text(text):
        await _finish_tarot_session(update, user_id)
        return

    state = get_user_state(user_id)
    source_session = get_tarot_session(user_id)
    if source_session is None:
        clear_tarot_session(user_id)
        await message.reply_text("Сессия не найдена. Начните заново с /tarot", reply_markup=ReplyKeyboardRemove())
        return

    if text == "🔄 Новый расклад":
        session = deepcopy(source_session)
        session.update(
            spread_type=SpreadType.CLASSIC.value,
            drawn_cards=[],
            history=[],
            waiting_for_question=True,
            last_activity_at=time.time(),
        )
        session.pop("pending_idle_text", None)
        session.pop("pending_idle_token", None)
        set_tarot_session(user_id, session)
        await cancel_interaction(user_id)
        await message.reply_text(
            "🔄 Расклад сброшен. Пожалуйста, задайте ваш новый вопрос, и я вытяну карты.",
            reply_markup=ReplyKeyboardMarkup([[TAROT_END_SESSION_TEXT]], resize_keyboard=True),
        )
        return

    if await reject_busy_interaction(user_id, message.reply_text):
        return

    if state.interaction is not None and state.interaction.task is not None:
        await message.reply_text("⏳ Дождитесь ответа таролога или завершите текущий сеанс.")
        return
    if _is_tarot_session_idle(source_session):
        await _send_idle_route_choice(message, user_id, source_session, text)
        return

    owner = begin_interaction(user_id, "tarot")
    session = deepcopy(source_session)
    session["last_activity_at"] = time.time()
    session.pop("pending_idle_text", None)
    session.pop("pending_idle_token", None)
    history = session.setdefault("history", [])

    async def turn() -> None:
        status_msg = None
        try:
            async with private_interaction(owner) as allowed:
                if not allowed:
                    if owner.current():
                        await message.reply_text("Запрос устарел. Начните новый сеанс с /tarot.")
                    return
                if text == "🃏 Достать 1 карту" and not session.get("waiting_for_question"):
                    new_card = draw_cards(1)[0]
                    session.setdefault("drawn_cards", []).append(new_card)
                    system_update = f"Вы вытянули дополнительную уточняющую карту: {new_card['name']} ({new_card['orientation']}). Значение: {', '.join(new_card.get('meanings', [])[:3])}"
                    history.append(
                        {
                            "role": "user",
                            "parts": [f"[SYSTEM: {system_update}]. Прокомментируй её появление и свяжи с предыдущими."],
                        }
                    )
                    status_text = "⏳ **Таролог вглядывается в новую карту... Пожалуйста, подождите.**"
                else:
                    first = session.get("waiting_for_question", False)
                    question_context = session.get("question_context") if first else None
                    shortcut = text in {TAROT_COMPATIBILITY_QUESTION_TEXT, t("compat.draw_button", "en")}
                    question = (
                        question_context
                        if question_context and shortcut
                        else f"{question_context}\n\n{text}"
                        if question_context
                        else text
                    )
                    history.append({"role": "user", "parts": [question]})
                    if first:
                        session["drawn_cards"] = draw_cards(3)
                        session["waiting_for_question"] = False
                        card_names = ", ".join(card["name"] for card in session["drawn_cards"])
                        status_text = f"⏳ **Таролог вглядывается в карты... Пожалуйста, подождите.**\n\n🔮 *Вытянутые карты:*\n{card_names}"
                    else:
                        status_text = "⏳ **Таролог обдумывает ваш вопрос... Пожалуйста, подождите.**"
                if not await interaction_current(owner):
                    return
                formatted, parse_mode = TelegramFormatter.format_text(status_text)
                status_msg = await message.reply_text(formatted, parse_mode=parse_mode)
                if not await interaction_current(owner):
                    return
                tarot_ctx = "".join(
                    f"Карта {idx + 1}: {card['name']} ({card['orientation']}) - {', '.join(card.get('meanings', [])[:3])}\n"
                    for idx, card in enumerate(session.get("drawn_cards", []))
                )
                sys_prompt = _build_tarot_system_prompt(SpreadType.CLASSIC, tarot_ctx, "")
                sys_prompt += "\nВедите диалог как таролог, отвечая на вопросы пользователя по этому раскладу."
                from app.process_policies import execute_text_process

                response_text, _ = await execute_text_process(
                    "tarot.chat",
                    ("gemini-3.1-flash-lite",),
                    router=get_provider_router(),
                    history=history,
                    system_instruction=sys_prompt,
                    user_id=user_id,
                    chat_id=chat_id,
                )
                if not await interaction_current(owner):
                    return
                formatted, parse_mode = TelegramFormatter.format_text(response_text)
                reply_markup = ReplyKeyboardMarkup(
                    [["🃏 Достать 1 карту", "🔄 Новый расклад"], [TAROT_END_SESSION_TEXT]],
                    resize_keyboard=True,
                )
                chunks = split_text_safe(formatted)
                for index, chunk in enumerate(chunks):
                    if not await interaction_current(owner):
                        return
                    await message.reply_text(
                        chunk, parse_mode=parse_mode, reply_markup=reply_markup if index == len(chunks) - 1 else None
                    )
                if not await interaction_current(owner):
                    return
                history.append({"role": "model", "parts": [response_text]})
                if state.tarot_session is source_session:
                    state.tarot_session = session
                    from app.state import _schedule_persist

                    _schedule_persist(state)
        except Exception as exc:
            logging.error("Tarot processing error: %s", exc)
            if await interaction_current(owner):
                await message.reply_text("Извините, карты затуманены. Попробуйте снова.")
        finally:
            if status_msg is not None:
                try:
                    await status_msg.delete()
                except Exception:
                    pass

    await run_interaction(owner, turn)


@authorized_only
@safe_handler("Произошла ошибка при выборе режима обработки")
async def handle_tarot_idle_choice_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from app.handlers.interaction_work import reject_busy_interaction

    query = update.callback_query
    message = update.effective_message
    user = update.effective_user
    if query is None or query.data is None or message is None or user is None:
        return
    user_id = user.id
    if not owns_tarot_chat(update.effective_chat, user_id):
        await query.answer("Эта кнопка работает только в личном чате с ботом.")
        return
    await ensure_state_loaded(user_id)
    if await reject_busy_interaction(user_id, query.answer):
        return
    session = get_tarot_session(user_id)
    pending_text = (session or {}).get("pending_idle_text")

    await query.answer()

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else None
    if session is not get_tarot_session(user_id) or token != (session or {}).get("pending_idle_token"):
        await query.edit_message_text("Запрос уже устарел. Напишите его заново.")
        return

    if not session or not pending_text:
        await query.edit_message_text("Запрос уже устарел. Напишите его заново.")
        return

    if action == "continue":
        session = deepcopy(session)
        session.pop("pending_idle_token", None)
        session.pop("pending_idle_text", None)
        session["last_activity_at"] = time.time()
        set_tarot_session(user_id, session)
        await query.edit_message_text("🔮 Продолжаю сеанс Таро...")
        proxy_message = SimpleNamespace(
            text=pending_text,
            from_user=update.effective_user,
            chat=update.effective_chat,
            reply_text=message.reply_text,
            photo=(),
            document=None,
            voice=None,
            caption=None,
        )
        proxy_update = SimpleNamespace(
            update_id=getattr(update, "update_id", None),
            message=proxy_message,
            effective_message=proxy_message,
            effective_user=update.effective_user,
            effective_chat=update.effective_chat,
            callback_query=None,
        )
        await handle_tarot_message(proxy_update, context)
        return

    if action == "llm":
        await leave_tarot_for_chat(user_id, message)
        await query.edit_message_text("🤔 Думаю...")
        from app.handlers.agent import process_long_request

        await process_long_request(message, update, context, text_override=pending_text)
        return

    await query.edit_message_text("Неизвестный выбор. Напишите запрос заново.")
