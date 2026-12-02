"""Horoscope subscription flow — DM conversation handler.

Entry points:
  1. Deep link: /start subscribe_horoscope_{sign}
     → Landed in DM; we greet and open the setup wizard.
  2. Callback: horo_sub:* — inline button actions within the wizard.

State machine (PTB ConversationHandler):
  CHOOSE_SIGN     → user picks / confirms zodiac sign
  CHOOSE_TIME_TODAY    → pick morning time (or skip)
  CHOOSE_TIME_TOMORROW → pick evening time (or skip)
  CHOOSE_TZ       → if offset unknown, ask; or auto-detect from Telegram
  CONFIRM         → show summary, save, done

Commands:
  /horoscope_settings — re-open the settings panel at any time
  /horoscope_stop     — cancel all deliveries
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from app.handlers.callback_input import callback_argument, editable_callback
from app.handlers.conversation import suppress_hybrid_conversation_handler_warning
from app.handlers.menu_intents import COMPATIBILITY_ENTRY_RE, NATAL_MENU_RE, TAROT_MENU_RE
from app.horoscope_signs import HOROSCOPE_SIGN_LABELS
from app.natal.city_catalog import nearest_city_timezone, search_cities
from app.repos.horoscope_subscriptions import (
    delete_horoscope_subscription,
    get_horoscope_subscription,
    upsert_horoscope_subscription,
)
from app.utils.background_tasks import submit_task

logger = logging.getLogger(__name__)

CHOOSE_SIGN: Final = "HS_SIGN"
CHOOSE_TIME_TODAY: Final = "HS_TIME_TODAY"
CHOOSE_TIME_TOMORROW: Final = "HS_TIME_TOMORROW"
CHOOSE_TZ: Final = "HS_TZ"
CONFIRM: Final = "HS_CONFIRM"

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_COMMON_TIMES_MORNING = ["07:00", "08:00", "09:00", "10:00"]
_COMMON_TIMES_EVENING = ["19:00", "20:00", "21:00", "22:00"]


def _sign_keyboard() -> InlineKeyboardMarkup:
    rows = []
    signs = list(HOROSCOPE_SIGN_LABELS.items())
    for i in range(0, len(signs), 3):
        chunk = signs[i : i + 3]
        rows.append([InlineKeyboardButton(label, callback_data=f"horo_sign:{key}") for key, label in chunk])
    return InlineKeyboardMarkup(rows)


def _time_keyboard(slot: str, times: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(t, callback_data=f"horo_time_{slot}:{t}") for t in times]]
    rows.append([InlineKeyboardButton("⏭ Пропустить (не получать)", callback_data=f"horo_time_{slot}:skip")])
    return InlineKeyboardMarkup(rows)


def _tz_keyboard() -> InlineKeyboardMarkup:
    offsets = [
        ("UTC−8", -8),
        ("UTC−5", -5),
        ("UTC+0", 0),
        ("UTC+1", 1),
        ("UTC+2", 2),
        ("UTC+3 (МСК)", 3),
        ("UTC+4", 4),
        ("UTC+5", 5),
        ("UTC+6", 6),
        ("UTC+7", 7),
        ("UTC+8", 8),
    ]
    rows = []
    for i in range(0, len(offsets), 3):
        chunk = offsets[i : i + 3]
        rows.append([InlineKeyboardButton(label, callback_data=f"horo_tz:{off}") for label, off in chunk])
    return InlineKeyboardMarkup(rows)


def _location_request_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📍 Отправить локацию", request_location=True)],
            [KeyboardButton("⌨️ Выбрать вручную из списка")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def _get_utc_offset_from_tz(tz_name: str) -> int:
    try:
        offset = datetime.now(ZoneInfo(tz_name)).utcoffset()
        return int(offset.total_seconds() / 3600) if offset is not None else 0
    except Exception:
        return 0


def _summary_text(sign: str, time_today: str | None, time_tomorrow: str | None, utc_offset: int) -> str:
    sign_label = HOROSCOPE_SIGN_LABELS.get(sign, sign)
    today_str = f"🌅 Утренний (сегодня): <b>{time_today}</b>" if time_today else "🌅 Утренний: <i>отключён</i>"
    tomorrow_str = f"🌙 Вечерний (завтра): <b>{time_tomorrow}</b>" if time_tomorrow else "🌙 Вечерний: <i>отключён</i>"
    tz_sign = "+" if utc_offset >= 0 else ""
    return (
        f"✨ <b>Гороскоп по подписке</b>\n\n"
        f"Знак: {sign_label}\n"
        f"{today_str}\n"
        f"{tomorrow_str}\n"
        f"Часовой пояс: UTC{tz_sign}{utc_offset}\n\n"
        f"Всё верно?"
    )


def _confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Сохранить", callback_data="horo_confirm:yes"),
                InlineKeyboardButton("✏️ Изменить", callback_data="horo_confirm:edit"),
            ]
        ]
    )


def _horoscope_invite_text() -> str:
    return (
        "⭐ <b>Ежедневный гороскоп в удобное время</b>\n\n"
        "Можно получать короткий прогноз утром на сегодня и/или вечером на завтра. "
        "Я буду учитывать ваш знак, выбранное время и часовой пояс.\n\n"
        "Это не приговор и не инструкция, а мягкая подсказка на день: общий фон, фокус, отношения, дела и ресурс.\n\n"
        "Настройки можно изменить в /horoscope_settings, отключить доставку — /horoscope_stop."
    )


async def start_subscribe_horoscope(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    """Called from /start handler when payload starts with 'subscribe_horoscope_' or via callback."""
    query = await editable_callback(update)
    if update.callback_query is not None and query is None:
        return ConversationHandler.END
    if query is not None:
        await query.answer()
    message = update.effective_message
    if message is None:
        return ConversationHandler.END
    chat = update.effective_chat
    if query is not None and chat is None:
        return ConversationHandler.END

    if update.effective_user:
        sub = await get_horoscope_subscription(update.effective_user.id)
        if sub:
            await _show_subscription_settings(message, sub)
            return ConversationHandler.END

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    payload: str = user_data.get("horo_payload", "")
    sign = payload.replace("subscribe_horoscope_", "").lower().strip()

    if query is not None and query.data == "start_horoscope":
        sign = ""

    if sign not in HOROSCOPE_SIGN_LABELS:
        sign = ""

    user_data["horo_sign"] = sign

    if sign:
        text = (
            f"✨ <b>Настройка гороскопа</b>\n\n"
            f"Выбран знак <b>{HOROSCOPE_SIGN_LABELS[sign]}</b>. Дальше настроим утренний и вечерний слот, "
            f"а также часовой пояс для точной доставки.\n\n"
            f"Подтвердите знак или выберите другой:"
        )
    else:
        text = (
            "✨ <b>Настройка гороскопа</b>\n\n"
            "Выберите знак зодиака. После этого можно будет включить утренний прогноз на сегодня "
            "и/или вечерний прогноз на завтра."
        )

    if query is not None and chat is not None:
        await context.bot.send_message(
            chat_id=chat.id,
            text=text,
            parse_mode="HTML",
            reply_markup=_sign_keyboard(),
        )
    else:
        await message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=_sign_keyboard(),
        )
    return CHOOSE_SIGN


async def on_sign_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return CHOOSE_SIGN
    await query.answer()

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    sign = callback_argument(query)
    if sign not in HOROSCOPE_SIGN_LABELS:
        return CHOOSE_SIGN
    user_data["horo_sign"] = sign

    await query.edit_message_text(
        f"<b>{HOROSCOPE_SIGN_LABELS[sign]}</b> — отлично!\n\n"
        f"🌅 В какое время отправлять <b>гороскоп на сегодня</b> (утром)?\n"
        f"Укажите или выберите, либо нажмите «Пропустить»:",
        parse_mode="HTML",
        reply_markup=_time_keyboard("today", _COMMON_TIMES_MORNING),
    )
    return CHOOSE_TIME_TODAY


async def on_time_today_btn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return CHOOSE_TIME_TODAY
    await query.answer()

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    value = callback_argument(query)
    if value != "skip" and not _TIME_RE.fullmatch(value):
        return CHOOSE_TIME_TODAY
    user_data["horo_time_today"] = None if value == "skip" else value

    await query.edit_message_text(
        "🌙 В какое время отправлять <b>гороскоп на завтра</b> (вечером)?\n"
        "Укажите или выберите, либо нажмите «Пропустить»:",
        parse_mode="HTML",
        reply_markup=_time_keyboard("tomorrow", _COMMON_TIMES_EVENING),
    )
    return CHOOSE_TIME_TOMORROW


async def on_time_today_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    """Handle free-text time input like '09:30'."""
    if not update.message or not update.message.text:
        return CHOOSE_TIME_TODAY
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    raw = update.message.text.strip()
    if not _TIME_RE.match(raw):
        await update.message.reply_text(
            "❌ Неверный формат. Введите время в формате <code>ЧЧ:ММ</code> (например <code>09:00</code>).",
            parse_mode="HTML",
        )
        return CHOOSE_TIME_TODAY

    user_data["horo_time_today"] = raw
    await update.message.reply_text(
        "🌙 В какое время отправлять <b>гороскоп на завтра</b> (вечером)?\n"
        "Укажите или выберите, либо нажмите «Пропустить»:",
        parse_mode="HTML",
        reply_markup=_time_keyboard("tomorrow", _COMMON_TIMES_EVENING),
    )
    return CHOOSE_TIME_TOMORROW


async def on_time_tomorrow_btn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return CHOOSE_TIME_TOMORROW
    await query.answer()
    message = update.effective_message
    if message is None:
        return CHOOSE_TIME_TOMORROW

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    value = callback_argument(query)
    if value != "skip" and not _TIME_RE.fullmatch(value):
        return CHOOSE_TIME_TOMORROW
    user_data["horo_time_tomorrow"] = None if value == "skip" else value

    text = (
        "🌍 <b>Настройка часового пояса</b>\n\n"
        "Напишите <b>название вашего города</b> (например, Москва, Киев) "
        "или нажмите кнопку «Отправить локацию».\n\n"
        "Бот автоматически рассчитает смещение UTC."
    )
    await message.delete()
    await context.bot.send_message(
        chat_id=message.chat_id,
        text=text,
        reply_markup=_location_request_keyboard(),
        parse_mode="HTML",
    )
    return CHOOSE_TZ


async def on_time_tomorrow_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return CHOOSE_TIME_TOMORROW
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    raw = update.message.text.strip()
    if not _TIME_RE.match(raw):
        await update.message.reply_text(
            "❌ Неверный формат. Введите время в формате <code>ЧЧ:ММ</code> (например <code>20:00</code>).",
            parse_mode="HTML",
        )
        return CHOOSE_TIME_TOMORROW

    user_data["horo_time_tomorrow"] = raw
    text = (
        "🌍 <b>Настройка часового пояса</b>\n\n"
        "Напишите <b>название вашего города</b> (например, Москва, Киев) "
        "или нажмите кнопку «Отправить локацию».\n\n"
        "Бот автоматически рассчитает смещение UTC."
    )
    await update.message.reply_text(
        text,
        reply_markup=_location_request_keyboard(),
        parse_mode="HTML",
    )
    return CHOOSE_TZ


async def _show_summary(message, user_data: dict) -> str:
    sign = user_data.get("horo_sign", "aries")
    time_today = user_data.get("horo_time_today")
    time_tomorrow = user_data.get("horo_time_tomorrow")
    utc_offset = user_data.get("horo_utc_offset", 3)

    dummy = await message.reply_text("⏳", reply_markup=ReplyKeyboardRemove())
    await dummy.delete()

    await message.reply_text(
        _summary_text(sign, time_today, time_tomorrow, utc_offset),
        parse_mode="HTML",
        reply_markup=_confirm_keyboard(),
    )
    return CONFIRM


async def on_tz_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.location:
        return CHOOSE_TZ
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    lat = update.message.location.latitude
    lon = update.message.location.longitude
    tz_name = nearest_city_timezone(lat, lon)
    if not tz_name:
        await update.message.reply_text(
            "Не удалось определить часовой пояс. Выберите из списка:", reply_markup=_tz_keyboard()
        )
        return CHOOSE_TZ
    utc_offset = _get_utc_offset_from_tz(tz_name)
    user_data["horo_utc_offset"] = utc_offset
    return await _show_summary(update.message, user_data)


async def on_tz_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return CHOOSE_TZ
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    query = update.message.text.strip()
    cities = search_cities(query)
    if not cities:
        await update.message.reply_text(
            "Город не найден. Попробуйте написать по-другому или выберите из списка:", reply_markup=_tz_keyboard()
        )
        return CHOOSE_TZ
    city = cities[0]
    utc_offset = _get_utc_offset_from_tz(city.timezone)
    user_data["horo_utc_offset"] = utc_offset
    await update.message.reply_text(f"Определен город: <b>{city.name}</b>", parse_mode="HTML")
    return await _show_summary(update.message, user_data)


async def on_tz_manual(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message:
        return CHOOSE_TZ
    await update.message.reply_text("🌍 Укажите ваш часовой пояс (UTC-смещение):", reply_markup=_tz_keyboard())
    return CHOOSE_TZ


async def on_tz_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return CHOOSE_TZ
    await query.answer()

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    try:
        utc_offset = int(callback_argument(query))
    except ValueError:
        return CHOOSE_TZ
    if not -12 <= utc_offset <= 14:
        return CHOOSE_TZ
    user_data["horo_utc_offset"] = utc_offset

    sign = user_data.get("horo_sign", "aries")
    time_today = user_data.get("horo_time_today")
    time_tomorrow = user_data.get("horo_time_tomorrow")

    await query.edit_message_text(
        _summary_text(sign, time_today, time_tomorrow, utc_offset),
        parse_mode="HTML",
        reply_markup=_confirm_keyboard(),
    )
    return CONFIRM


async def on_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return CONFIRM
    await query.answer()

    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END

    action = callback_argument(query)
    if action == "edit":
        await query.edit_message_text(
            "✨ Выберите ваш знак зодиака:",
            reply_markup=_sign_keyboard(),
        )
        return CHOOSE_SIGN
    if action != "yes":
        return CONFIRM

    user_id = update.effective_user.id if update.effective_user else None
    if not user_id:
        await query.edit_message_text("❌ Не удалось определить пользователя.")
        return ConversationHandler.END

    sign = user_data.get("horo_sign", "aries")
    time_today = user_data.get("horo_time_today")
    time_tomorrow = user_data.get("horo_time_tomorrow")
    utc_offset = user_data.get("horo_utc_offset", 3)

    ok = await upsert_horoscope_subscription(
        user_id=user_id,
        sign=sign,
        time_today=time_today,
        time_tomorrow=time_tomorrow,
        utc_offset=utc_offset,
        is_active=True,
    )

    if ok:
        sign_label = HOROSCOPE_SIGN_LABELS.get(sign, sign)
        parts = []
        if time_today:
            parts.append(f"🌅 Утренний гороскоп (сегодня): <b>{time_today}</b>")
        if time_tomorrow:
            parts.append(f"🌙 Вечерний гороскоп (завтра): <b>{time_tomorrow}</b>")
        delivery_lines = "\n".join(parts) if parts else "⚠️ Оба слота отключены — доставки не будет."

        await query.edit_message_text(
            f"✅ <b>Подписка сохранена!</b>\n\n"
            f"Знак: {sign_label}\n"
            f"{delivery_lines}\n\n"
            f"Чтобы изменить — /horoscope_settings\n"
            f"Чтобы отключить — /horoscope_stop",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([]),
        )
    else:
        await query.edit_message_text("❌ Ошибка при сохранении подписки. Попробуйте позже.")

    _clear_horoscope_draft(user_data)

    return ConversationHandler.END


async def horoscope_settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    """Show the subscription management panel from any state."""
    if not update.message or not update.effective_user:
        return ConversationHandler.END

    user_id = update.effective_user.id
    sub = await get_horoscope_subscription(user_id)

    await _show_subscription_settings(update.message, sub)
    return ConversationHandler.END


async def _show_subscription_settings(message, sub: dict | None) -> None:
    """Render the saved subscription without starting or modifying a setup draft."""
    if sub:
        sign = sub.get("sign", "aries")
        time_today = sub.get("time_today")
        if time_today is not None and hasattr(time_today, "strftime"):
            time_today = time_today.strftime("%H:%M")
        time_tomorrow = sub.get("time_tomorrow")
        if time_tomorrow is not None and hasattr(time_tomorrow, "strftime"):
            time_tomorrow = time_tomorrow.strftime("%H:%M")
        utc_offset = sub.get("utc_offset", 3)
        is_active = sub.get("is_active", True)

        status = "✅ Активна" if is_active else "⏸ Приостановлена"
        sign_label = HOROSCOPE_SIGN_LABELS.get(sign, sign)
        today_str = f"🌅 Утро: <b>{time_today}</b>" if time_today else "🌅 Утро: <i>отключено</i>"
        tomorrow_str = f"🌙 Вечер: <b>{time_tomorrow}</b>" if time_tomorrow else "🌙 Вечер: <i>отключено</i>"
        tz_sign = "+" if utc_offset >= 0 else ""

        keyboard = InlineKeyboardMarkup(
            [
                _instant_horoscope_buttons(),
                [InlineKeyboardButton("✏️ Изменить подписку", callback_data="horo_settings:edit")],
                [
                    InlineKeyboardButton(
                        "⏸ Приостановить" if is_active else "▶️ Возобновить",
                        callback_data="horo_settings:toggle",
                    )
                ],
                [InlineKeyboardButton("🗑 Удалить подписку", callback_data="horo_settings:delete")],
            ]
        )

        await message.reply_text(
            f"<b>Ваша подписка на гороскоп</b>\n\n"
            f"Знак: {sign_label}\n"
            f"{today_str}\n"
            f"{tomorrow_str}\n"
            f"Часовой пояс: UTC{tz_sign}{utc_offset}\n"
            f"Статус: {status}\n\nПолучить прогноз прямо сейчас:",
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    else:
        await message.reply_text(
            "🔮 Гороскоп\n\nПолучите прогноз прямо сейчас без подписки или настройте ежедневную доставку.",
            reply_markup=InlineKeyboardMarkup(
                [
                    _instant_horoscope_buttons(),
                    [InlineKeyboardButton("✨ Оформить подписку", callback_data="start_horoscope")],
                ]
            ),
        )


def _instant_horoscope_buttons() -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("🔮 На сегодня", callback_data="horo_settings:now:today"),
        InlineKeyboardButton("🌙 На завтра", callback_data="horo_settings:now:tomorrow"),
    ]


async def horoscope_now_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """One-off delivery, independent of subscription state and scheduler bookkeeping."""
    query = await editable_callback(update)
    if query is None:
        return ConversationHandler.END
    message = update.effective_message
    user = update.effective_user
    if user is None or message is None:
        await query.answer()
        return ConversationHandler.END
    data = query.data
    parts = data.split(":") if isinstance(data, str) else []
    if (
        len(parts) not in (3, 4)
        or parts[:2] != ["horo_settings", "now"]
        or parts[2] not in ("today", "tomorrow")
        or (len(parts) == 4 and parts[3] not in HOROSCOPE_SIGN_LABELS)
    ):
        await query.answer("Неизвестный запрос. Откройте /horoscope заново.", show_alert=True)
        return ConversationHandler.END

    user_data = context.user_data
    if user_data is None:
        await query.answer()
        return ConversationHandler.END

    await query.answer("Готовлю гороскоп…")
    kind = parts[2]
    sub = await get_horoscope_subscription(user.id)
    sign = parts[3] if len(parts) == 4 else (sub or {}).get("sign", "")
    if sign not in HOROSCOPE_SIGN_LABELS:
        buttons = [
            InlineKeyboardButton(label, callback_data=f"horo_settings:now:{kind}:{value}")
            for value, label in HOROSCOPE_SIGN_LABELS.items()
        ]
        await message.reply_text(
            "Выберите знак для разового прогноза. Подписка не будет создана.",
            reply_markup=InlineKeyboardMarkup([buttons[i : i + 3] for i in range(0, len(buttons), 3)]),
        )
        return ConversationHandler.END

    if user_data.get("horo_now_busy"):
        await message.reply_text("Гороскоп уже готовится — дождитесь ответа.")
        return ConversationHandler.END
    last_success = user_data.get("horo_now_last_success")
    if last_success is not None and time.monotonic() - last_success < 10:
        await message.reply_text("Прогноз уже отправлен. Новый запрос будет доступен через несколько секунд.")
        return ConversationHandler.END

    user_data["horo_now_busy"] = True

    async def deliver_in_background() -> None:
        try:
            from app.handlers.scheduled_horoscopes import _deliver_horoscope

            async with asyncio.timeout(60):
                delivered = await _deliver_horoscope(context.bot, user.id, sign, kind)
            if delivered:
                user_data["horo_now_last_success"] = time.monotonic()
            else:
                await message.reply_text(
                    "Не удалось получить гороскоп. Попробуйте ещё раз; расписание подписки не изменено."
                )
        except Exception as exc:
            logger.warning("On-demand horoscope failed: %s", type(exc).__name__)
            await message.reply_text("Не удалось получить гороскоп. Попробуйте ещё раз чуть позже.")
        finally:
            user_data.pop("horo_now_busy", None)

    job = deliver_in_background()
    try:
        submit_task(job)
    except Exception:
        job.close()
        user_data.pop("horo_now_busy", None)
        await message.reply_text("Не удалось начать генерацию гороскопа. Попробуйте ещё раз.")
    return ConversationHandler.END


async def horoscope_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query or not update.effective_user:
        return ConversationHandler.END
    data = query.data
    if isinstance(data, str) and data.startswith("horo_settings:now:"):
        return await horoscope_now_callback(update, context)
    if data == "horo_settings:start":
        return await start_subscribe_horoscope(update, context)
    await query.answer()

    user_id = update.effective_user.id
    action = callback_argument(query)

    if action == "edit":
        user_data = context.user_data
        if user_data is None:
            return ConversationHandler.END
        sub = await get_horoscope_subscription(user_id)
        if sub:
            user_data["horo_sign"] = sub.get("sign", "aries")
        await query.edit_message_text(
            "✨ Выберите ваш знак зодиака:",
            reply_markup=_sign_keyboard(),
        )
        return CHOOSE_SIGN

    if action == "dismiss":
        await query.edit_message_text(
            "Хорошо, больше не буду предлагать 🙏",
            reply_markup=InlineKeyboardMarkup([]),
        )
        return ConversationHandler.END

    if action == "toggle":
        sub = await get_horoscope_subscription(user_id)
        if sub:
            new_active = not sub.get("is_active", True)
            await upsert_horoscope_subscription(user_id=user_id, is_active=new_active)
            status = "▶️ Возобновлена" if new_active else "⏸ Приостановлена"
            await query.edit_message_text(f"Подписка {status}.", reply_markup=InlineKeyboardMarkup([]))
        return ConversationHandler.END

    if action == "delete":
        await delete_horoscope_subscription(user_id)
        await query.edit_message_text("🗑 Подписка удалена.", reply_markup=InlineKeyboardMarkup([]))
        return ConversationHandler.END

    return ConversationHandler.END


async def horoscope_stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.effective_user:
        return ConversationHandler.END
    user_id = update.effective_user.id
    await delete_horoscope_subscription(user_id)
    await update.message.reply_text("🗑 Подписка на гороскоп отменена.")
    return ConversationHandler.END


import re

HOROSCOPE_INTENT_RE = re.compile(
    r"^\s*(?:гороскоп|настройка гороскопа|подписка на гороскоп)\s*[?!.]*\s*$", re.IGNORECASE
)


def _clear_horoscope_draft(user_data: dict | None) -> None:
    if user_data is None:
        return
    for key in ("horo_sign", "horo_time_today", "horo_time_tomorrow", "horo_utc_offset", "horo_payload"):
        user_data.pop(key, None)


async def on_tarot_during_horoscope(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    from app.handlers.cmd_tarot import tarot_command

    if await tarot_command(update, context):
        _clear_horoscope_draft(context.user_data)
        return ConversationHandler.END
    return None


async def on_natal_during_horoscope(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Finish this draft; the later handler group opens the natal conversation."""
    _clear_horoscope_draft(context.user_data)
    return ConversationHandler.END


async def on_compatibility_during_horoscope(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Release horoscope ownership for the later compatibility menu handler."""
    return await on_natal_during_horoscope(update, context)


def build_horoscope_subscription_handler() -> ConversationHandler:
    """Return a ConversationHandler for the horoscope subscription wizard.

    The conversation is entered via:
      - start_subscribe_horoscope() called from the /start deep link handler
      - /horoscope_settings command (opens existing sub settings)
      - text intent "гороскоп"

    It also registers standalone /horoscope_stop and horo_settings:* callbacks.
    """
    private_text = filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND
    menu_switches: list[BaseHandler[Update, ContextTypes.DEFAULT_TYPE, Any]] = [
        MessageHandler(
            filters.UpdateType.MESSAGE
            & filters.ChatType.PRIVATE
            & filters.TEXT
            & filters.Regex(COMPATIBILITY_ENTRY_RE),
            on_compatibility_during_horoscope,
        ),
        CommandHandler("compatibility", on_compatibility_during_horoscope),
        CallbackQueryHandler(on_compatibility_during_horoscope, pattern=r"^compat_(?:pick:|pair:|dates:|menu$)"),
        MessageHandler(private_text & filters.Regex(TAROT_MENU_RE), on_tarot_during_horoscope),
        MessageHandler(private_text & filters.Regex(NATAL_MENU_RE), on_natal_during_horoscope),
    ]
    with suppress_hybrid_conversation_handler_warning():
        return ConversationHandler(
            entry_points=[
                CommandHandler("horoscope_settings", horoscope_settings_command),
                CommandHandler("horoscope", horoscope_settings_command),
                MessageHandler(private_text & filters.Regex(HOROSCOPE_INTENT_RE), horoscope_settings_command),
                CallbackQueryHandler(start_subscribe_horoscope, pattern="^start_horoscope$"),
                CallbackQueryHandler(horoscope_settings_callback, pattern=r"^horo_settings:(?:start|edit)$"),
            ],
            states={
                CHOOSE_SIGN: [*menu_switches, CallbackQueryHandler(on_sign_chosen, pattern="^horo_sign:")],
                CHOOSE_TIME_TODAY: [
                    *menu_switches,
                    CallbackQueryHandler(on_time_today_btn, pattern="^horo_time_today:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_time_today_text),
                ],
                CHOOSE_TIME_TOMORROW: [
                    *menu_switches,
                    CallbackQueryHandler(on_time_tomorrow_btn, pattern="^horo_time_tomorrow:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_time_tomorrow_text),
                ],
                CHOOSE_TZ: [
                    *menu_switches,
                    MessageHandler(filters.LOCATION, on_tz_location),
                    MessageHandler(filters.Regex("^⌨️ Выбрать вручную из списка$"), on_tz_manual),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_tz_text),
                    CallbackQueryHandler(on_tz_chosen, pattern="^horo_tz:"),
                ],
                CONFIRM: [*menu_switches, CallbackQueryHandler(on_confirm, pattern="^horo_confirm:")],
            },
            fallbacks=[
                CommandHandler("horoscope_stop", horoscope_stop_command),
            ],
            allow_reentry=True,
            per_user=True,
            per_chat=True,
            per_message=False,
            name="horoscope_subscription",
            persistent=False,
        )


def register_horoscope_subscription_handler(application: Application) -> None:
    """Let the current horoscope owner finish before group 0 opens a natal form."""
    conversation = build_horoscope_subscription_handler()

    async def close_before_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        matched = conversation.check_update(update)
        if matched is not None:
            await conversation.handle_update(update, application, matched, context)

    async def close_before_compatibility(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await close_before_natal(update, context)

    natal_text = filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & filters.TEXT & filters.Regex(NATAL_MENU_RE)
    compatibility_text = (
        filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & filters.TEXT & filters.Regex(COMPATIBILITY_ENTRY_RE)
    )
    application.add_handler(MessageHandler(natal_text, close_before_natal), group=-88)
    application.add_handler(MessageHandler(compatibility_text, close_before_compatibility), group=-88)
    application.add_handler(CommandHandler("compatibility", close_before_compatibility), group=-88)
    application.add_handler(
        CallbackQueryHandler(close_before_compatibility, pattern=r"^compat_(?:pick:|pair:|dates:|menu$)"), group=-88
    )
    application.add_handler(conversation)


async def send_horoscope_invite(bot, user_id: int) -> bool:
    """Send a horoscope subscription invite DM to a user.

    Used by the admin manual offer-send flow (/api/admin/broadcast/send-offer).
    Mirrors the pattern of send_discovery_intro in daily_crocodile.py.
    Does NOT mark discovery_last_sent_at — the caller in web.py does that.

    Returns True on success, False on Telegram error.
    """
    from telegram.constants import ParseMode

    text = _horoscope_invite_text()
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⭐ Настроить гороскоп", callback_data="horo_settings:start")],
            [InlineKeyboardButton("Не сейчас", callback_data="horo_settings:dismiss")],
        ]
    )
    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return True
    except Exception as exc:
        logger.warning("send_horoscope_invite failed for user=%s: %s", user_id, exc)
        return False
