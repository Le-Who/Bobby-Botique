from __future__ import annotations

import html
import logging
import os
from calendar import monthrange
from collections.abc import Iterable
from datetime import date
from itertools import batched
from pathlib import Path
from typing import Any, Final

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from app.handlers.callback_input import callback_argument, editable_callback, is_inaccessible_message
from app.handlers.conversation import suppress_hybrid_conversation_handler_warning
from app.handlers.menu_intents import COMPATIBILITY_ENTRY_RE, HOROSCOPE_MENU_RE, TAROT_MENU_RE
from app.natal import city_catalog
from app.natal.city_catalog import CityRecord, CountryRecord, find_city_by_id, search_cities, search_countries
from app.natal.geocoding import GeocodingError, resolve_local_birth_datetime
from app.natal.intent import NATAL_INTENT_RE, NATAL_SLASH_ALIAS_RE
from app.natal.models import BirthInput, NatalReport, ReportType, TimePrecision
from app.natal.parser import (
    BirthInputParseError,
    BirthTimeParseError,
    normalize_birth_date,
    normalize_focus,
    parse_birth_table,
    parse_birth_time,
)
from app.natal.placements import sign_label
from app.natal.private_work import capture_natal_epoch
from app.natal.service import NatalAccessRevoked, create_natal_report

logger = logging.getLogger(__name__)

NATAL_MODE: Final = "NATAL_MODE"
NATAL_TABLE: Final = "NATAL_TABLE"
NATAL_DATE: Final = "NATAL_DATE"
NATAL_TIME_PRECISION: Final = "NATAL_TIME_PRECISION"
NATAL_TIME_VALUE: Final = "NATAL_TIME_VALUE"
NATAL_COUNTRY: Final = "NATAL_COUNTRY"
NATAL_PLACE: Final = "NATAL_PLACE"
NATAL_FOCUS: Final = "NATAL_FOCUS"
NATAL_CONFIRM: Final = "NATAL_CONFIRM"

_NATAL_KEYS = {
    "natal_memory_epoch",
    "natal_birth_input",
    "natal_editing",
    "natal_date",
    "natal_date_day",
    "natal_date_month",
    "natal_date_year",
    "natal_date_picker_view",
    "natal_date_year_page",
    "natal_time_precision",
    "natal_time_value",
    "natal_time_hour",
    "natal_time_minute",
    "natal_time_picker_view",
    "natal_time_minute_page",
    "natal_time_range_target",
    "natal_time_range_start_hour",
    "natal_time_range_start_minute",
    "natal_time_range_end_hour",
    "natal_time_range_end_minute",
    "natal_country_code",
    "natal_country",
    "natal_place",
    "natal_place_data",
    "natal_focus",
    "natal_mode",
    "natal_report_type",
    "natal_flow_message",
}

_NATAL_COVER_FILE_ID_KEY: Final = "natal_cover_file_id"
_NATAL_COVER_PATH: Final = Path(__file__).resolve().parents[2] / "artifacts" / "natal_cover_provided.png"
_natal_cover_file_id_cache = ""

_TIME_PRECISION_LABELS: Final[dict[str, tuple[TimePrecision, str]]] = {
    "exact": (TimePrecision.EXACT, "точное"),
    "approximate": (TimePrecision.APPROXIMATE, "примерное"),
    "range": (TimePrecision.RANGE, "диапазон"),
    "unknown": (TimePrecision.UNKNOWN, "неизвестно"),
}

_FOCUS_LABELS: Final[dict[str, str]] = {
    "general": "общий",
    "relationships": "отношения",
    "career": "карьера",
    "psychology": "психология",
    "brief": "кратко",
}

_FOCUS_RESULT_LABELS: Final[dict[str, str]] = {
    "general": "общий разбор",
    "relationships": "отношения",
    "career": "карьера",
    "psychology": "психология",
    "brief": "краткий разбор",
}

_TIME_PRECISION_RESULT_LABELS: Final[dict[TimePrecision, str]] = {
    TimePrecision.EXACT: "точное время",
    TimePrecision.APPROXIMATE: "примерное время",
    TimePrecision.RANGE: "диапазон времени",
    TimePrecision.UNKNOWN: "время неизвестно",
}

_RU_MONTHS_GENITIVE: Final[dict[int, str]] = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}

_RU_MONTHS_NOMINATIVE: Final[dict[int, str]] = {
    1: "январь",
    2: "февраль",
    3: "март",
    4: "апрель",
    5: "май",
    6: "июнь",
    7: "июль",
    8: "август",
    9: "сентябрь",
    10: "октябрь",
    11: "ноябрь",
    12: "декабрь",
}

_DATE_PICKER_YEAR_MIN: Final = 1900
_DATE_PICKER_YEAR_PAGE_SIZE: Final = 20
_DATE_PICKER_DEFAULT_YEAR_PAGE: Final = 1990


async def natal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str | None:
    if getattr(update, "callback_query", None) is not None:
        query = await editable_callback(update)
        if query is None:
            return None
        await query.answer()
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    user = update.effective_user
    if not message or user is None or is_inaccessible_message(message):
        return ConversationHandler.END
    if getattr(getattr(update, "effective_chat", None), "type", "private") != "private":
        await message.reply_text(
            "Откройте /natal в личном чате с ботом. Данные рождения лучше оставить в личной переписке."
        )
        return ConversationHandler.END
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    from app.handlers.compatibility import clear_compatibility_input

    clear_compatibility_input(user_data)
    clear_natal_user_data(user_data)
    if not _natal_reports_enabled_for_handler():
        await message.reply_text("Натальные карты временно недоступны.")
        return ConversationHandler.END
    epoch = await capture_natal_epoch(user.id)
    if epoch is None:
        await message.reply_text("Не удалось начать разбор. Попробуйте /natal ещё раз.")
        return ConversationHandler.END
    user_data["natal_memory_epoch"] = epoch
    flow_message = await message.reply_text(
        "Натальная карта и матрица судьбы\n\n"
        "Для матрицы достаточно даты рождения. Для карты нужен ещё город. "
        "Если точное время рождения неизвестно, можно указать промежуток или пропустить время.\n\n"
        "Вы можете получить оба разбора в одном отчёте. Толкования — повод для размышления.",
        reply_markup=_mode_keyboard(),
    )
    user_data["natal_flow_message"] = flow_message
    return NATAL_MODE


async def on_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return NATAL_MODE
    await query.answer()
    user_data = context.user_data
    mode = callback_argument(query)
    if mode == "cancel":
        clear_natal_user_data(user_data)
        await query.edit_message_text("Отменено.")
        return ConversationHandler.END
    if user_data is None:
        return ConversationHandler.END
    if mode == "choose":
        await _show_flow_prompt(update, context, "Какой разбор подготовить?", reply_markup=_format_keyboard())
        return NATAL_MODE
    if mode not in {"table", "matrix", "step", "combined"}:
        return NATAL_MODE
    if "natal_memory_epoch" not in user_data:
        user = update.effective_user
        if user is None:
            return ConversationHandler.END
        epoch = await capture_natal_epoch(user.id)
        if epoch is None:
            await _show_flow_prompt(update, context, "Не удалось начать разбор. Попробуйте /natal ещё раз.")
            return ConversationHandler.END
        user_data["natal_memory_epoch"] = epoch
    user_data["natal_mode"] = mode
    if mode == "table":
        user_data["natal_report_type"] = ReportType.NATAL
        await _show_flow_prompt(
            update,
            context,
            "Скопируйте и заполните:\n\n"
            "Дата рождения:\n"
            "Время рождения: точное / примерное / диапазон / неизвестно\n"
            "Если точное или примерное:\n"
            "Если диапазон:\n"
            "Страна рождения:\n"
            "Место рождения:\n"
            "Фокус разбора: общий / отношения / карьера / психология / кратко",
        )
        return NATAL_TABLE
    if mode == "matrix":
        user_data["natal_report_type"] = ReportType.DESTINY_MATRIX
    elif mode == "combined":
        user_data["natal_report_type"] = ReportType.COMBINED
    else:
        user_data["natal_report_type"] = ReportType.NATAL
    await _show_date_picker(update, context)
    return NATAL_DATE


async def on_table_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return NATAL_TABLE
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    raw_text = update.message.text
    await _delete_user_message(update)
    try:
        birth_input = parse_birth_table(raw_text)
    except BirthInputParseError as exc:
        await _show_flow_prompt(update, context, f"Не удалось разобрать данные: {exc}")
        return NATAL_TABLE
    local_birth_input = _birth_input_with_local_city(birth_input)
    if local_birth_input is None:
        await _show_flow_prompt(update, context, "Город не найден в выбранной стране. Введите ближайший крупный город.")
        return NATAL_TABLE
    try:
        _check_local_time(local_birth_input)
    except GeocodingError as exc:
        await _show_flow_prompt(update, context, str(exc))
        return NATAL_TABLE
    user_data["natal_birth_input"] = local_birth_input
    await _show_flow_prompt(update, context, _confirmation_text(local_birth_input), reply_markup=_confirm_keyboard())
    return NATAL_CONFIRM


async def on_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return NATAL_DATE
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    await _delete_user_message(update)
    try:
        value = normalize_birth_date(update.message.text)
    except BirthInputParseError as exc:
        await _show_flow_prompt(update, context, str(exc), reply_markup=_date_picker_keyboard(user_data))
        return NATAL_DATE
    return await _accept_date(update, context, user_data, value)


async def _accept_date(update: Update, context: ContextTypes.DEFAULT_TYPE, user_data: dict, value: str) -> str:
    user_data["natal_date"] = value
    if user_data.get("natal_editing"):
        return await _review_steps(update, context, user_data)
    if _is_matrix_only_flow(user_data):
        await _show_flow_prompt(update, context, "Что выделить в разборе матрицы?", reply_markup=_focus_keyboard())
        return NATAL_FOCUS
    await _show_flow_prompt(update, context, "Время рождения известно?", reply_markup=_time_precision_keyboard())
    return NATAL_TIME_PRECISION


async def on_date_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = getattr(update, "callback_query", None)
    if not query:
        return NATAL_DATE
    user_data = context.user_data
    if user_data is None:
        await query.answer()
        return ConversationHandler.END
    data = str(query.data or "")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "done":
        selected = _selected_date_from_picker(user_data)
        if selected is None:
            await query.answer("Выберите день, месяц и год.")
            await _show_date_picker(update, context)
            return NATAL_DATE
        try:
            value = normalize_birth_date(selected.isoformat())
        except BirthInputParseError as exc:
            await query.answer(str(exc))
            return NATAL_DATE
        await query.answer()
        return await _accept_date(update, context, user_data, value)

    await query.answer()
    if action == "noop":
        return NATAL_DATE
    if action == "view" and len(parts) >= 3:
        user_data["natal_date_picker_view"] = parts[2]
    elif action == "day" and len(parts) >= 3:
        user_data["natal_date_day"] = _safe_int(parts[2])
        user_data["natal_date_picker_view"] = "month"
    elif action == "month" and len(parts) >= 3:
        user_data["natal_date_month"] = _safe_int(parts[2])
        _drop_invalid_selected_day(user_data)
        user_data["natal_date_picker_view"] = "year"
    elif action == "year" and len(parts) >= 3:
        user_data["natal_date_year"] = _safe_int(parts[2])
        _drop_invalid_selected_day(user_data)
        user_data["natal_date_picker_view"] = _next_missing_date_part(user_data)
    elif action == "year_page" and len(parts) >= 3:
        user_data["natal_date_year_page"] = _safe_int(parts[2])
        user_data["natal_date_picker_view"] = "year"
    await _show_date_picker(update, context)
    return NATAL_DATE


async def on_time_precision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = getattr(update, "callback_query", None)
    user_data = context.user_data
    if user_data is None:
        if query:
            await query.answer()
        return ConversationHandler.END
    if query:
        await query.answer()
        raw = query.data.replace("natal_time_precision:", "")
        precision, _label = _TIME_PRECISION_LABELS.get(raw, (TimePrecision.UNKNOWN, "неизвестно"))
    else:
        if not update.message or not update.message.text:
            return NATAL_TIME_PRECISION
        raw = (update.message.text or "").strip().lower()
        await _delete_user_message(update)
        if raw in {"неизвестно", "unknown", "не знаю"}:
            precision = TimePrecision.UNKNOWN
        elif raw in {"точное", "exact"}:
            precision = TimePrecision.EXACT
        elif raw in {"примерное", "approx", "approximate"}:
            precision = TimePrecision.APPROXIMATE
        elif raw in {"диапазон", "range"}:
            precision = TimePrecision.RANGE
        else:
            await _show_flow_prompt(
                update, context, "Время рождения известно?", reply_markup=_time_precision_keyboard()
            )
            return NATAL_TIME_PRECISION
    user_data["natal_time_precision"] = precision
    user_data.pop("natal_time_value", None)
    if precision == TimePrecision.UNKNOWN:
        return await _after_time(update, context, user_data)
    await _show_time_picker(update, context)
    return NATAL_TIME_VALUE


async def on_time_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = getattr(update, "callback_query", None)
    if not query:
        return NATAL_TIME_VALUE
    user_data = context.user_data
    if user_data is None:
        await query.answer()
        return ConversationHandler.END
    data = str(query.data or "")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "done":
        time_value = _selected_time_value_from_picker(user_data)
        if not time_value:
            await query.answer("Выберите время.")
            await _show_time_picker(update, context)
            return NATAL_TIME_VALUE
        await query.answer()
        user_data["natal_time_value"] = time_value
        return await _after_time(update, context, user_data)

    await query.answer()
    if action == "noop":
        return NATAL_TIME_VALUE
    if action == "view" and len(parts) >= 3:
        user_data["natal_time_picker_view"] = parts[2]
    elif action == "target" and len(parts) >= 3:
        user_data["natal_time_range_target"] = parts[2]
    elif action == "minute_page" and len(parts) >= 3:
        user_data["natal_time_minute_page"] = _safe_int(parts[2])
        user_data["natal_time_picker_view"] = "minute"
    elif action in {"hour", "minute"} and len(parts) >= 3:
        _set_time_picker_part(user_data, action, _safe_int(parts[2]))
        user_data["natal_time_picker_view"] = "minute" if action == "hour" else "hour"
    await _show_time_picker(update, context)
    return NATAL_TIME_VALUE


async def on_time_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return NATAL_TIME_VALUE
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    await _delete_user_message(update)
    try:
        single, start, end = parse_birth_time(
            user_data.get("natal_time_precision", TimePrecision.EXACT), update.message.text
        )
    except BirthInputParseError as exc:
        await _show_flow_prompt(update, context, str(exc), reply_markup=_time_picker_keyboard(user_data))
        return NATAL_TIME_VALUE
    user_data["natal_time_value"] = single or f"{start}–{end}"
    return await _after_time(update, context, user_data)


async def _after_time(update: Update, context: ContextTypes.DEFAULT_TYPE, user_data: dict) -> str:
    if user_data.get("natal_editing"):
        return await _review_steps(update, context, user_data)
    await _show_flow_prompt(update, context, "Страна рождения?", reply_markup=_country_entry_keyboard())
    return NATAL_COUNTRY


async def on_country(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return NATAL_COUNTRY
    query = update.message.text.strip()
    await _delete_user_message(update)
    matches = search_countries(query, limit=8)
    if not matches:
        await _show_flow_prompt(
            update, context, "Страна не найдена. Введите больше букв.", reply_markup=_input_keyboard("country")
        )
        return NATAL_COUNTRY
    await _show_flow_prompt(
        update,
        context,
        "Выберите страну из списка или введите больше букв для уточнения.",
        reply_markup=_country_keyboard(matches),
    )
    return NATAL_COUNTRY


async def on_country_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = getattr(update, "callback_query", None)
    if not query:
        return NATAL_COUNTRY
    await query.answer()
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    country_code = query.data.replace("natal_country:", "")
    country = search_countries(country_code, limit=1)
    country_display = country[0].display_name if country else country_code
    user_data["natal_country_code"] = country_code
    user_data["natal_country"] = country_display
    await _show_flow_prompt(
        update,
        context,
        f"Страна рождения: {country_display}\n\nГород рождения?",
        reply_markup=_place_entry_keyboard(country_code),
    )
    return NATAL_PLACE


async def on_place(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    if not update.message or not update.message.text:
        return NATAL_PLACE
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    query = update.message.text.strip()
    await _delete_user_message(update)
    country_code = user_data.get("natal_country_code")
    if not isinstance(country_code, str) or not country_code:
        await _show_flow_prompt(
            update, context, "Сначала выберите страну рождения.", reply_markup=_input_keyboard("country")
        )
        return NATAL_COUNTRY
    matches = search_cities(query, limit=8, country_code=country_code)
    if not matches:
        await _show_flow_prompt(
            update,
            context,
            "Город не найден. Введите больше букв или укажите ближайший крупный город.",
            reply_markup=_place_entry_keyboard(country_code),
        )
        return NATAL_PLACE
    await _show_flow_prompt(
        update,
        context,
        "Выберите город из списка или введите больше букв для уточнения.",
        reply_markup=_city_keyboard(matches),
    )
    return NATAL_PLACE


async def on_place_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return NATAL_PLACE
    await query.answer()
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    geoname_id = callback_argument(query)
    city = find_city_by_id(geoname_id)
    if city is None:
        await _show_flow_prompt(
            update, context, "Город не найден. Введите место рождения еще раз.", reply_markup=_input_keyboard("city")
        )
        return NATAL_PLACE
    country_code = user_data.get("natal_country_code")
    if not isinstance(country_code, str) or not country_code:
        await _show_flow_prompt(
            update, context, "Сначала выберите страну рождения.", reply_markup=_input_keyboard("country")
        )
        return NATAL_COUNTRY
    if city.country_code != country_code:
        await _show_flow_prompt(
            update,
            context,
            "Этот город не относится к выбранной стране. Введите город еще раз.",
            reply_markup=_input_keyboard("city"),
        )
        return NATAL_PLACE
    user_data["natal_place"] = city.display_name
    user_data["natal_place_data"] = _city_payload(city)
    if user_data.get("natal_editing"):
        return await _review_steps(update, context, user_data)
    await _show_flow_prompt(
        update,
        context,
        "Что выделить в разборе?",
        reply_markup=_focus_keyboard(),
    )
    return NATAL_FOCUS


async def on_place_missing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = update.callback_query
    if not query:
        return NATAL_PLACE
    await query.answer()
    user_data = context.user_data
    if user_data is None:
        return ConversationHandler.END
    await _show_flow_prompt(
        update,
        context,
        "Если вашего города нет в списке, введите ближайший крупный город рядом с местом рождения. "
        "Для натальной карты важны координаты и часовой пояс.",
        reply_markup=_place_entry_keyboard(user_data.get("natal_country_code")),
    )
    return NATAL_PLACE


async def on_focus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = getattr(update, "callback_query", None)
    user_data = context.user_data
    if user_data is None:
        if query:
            await query.answer()
        return ConversationHandler.END
    if query:
        await query.answer()
        focus_key = query.data.replace("natal_focus:", "")
        user_data["natal_focus"] = _FOCUS_LABELS.get(focus_key, "общий")
    else:
        if not update.message or not update.message.text:
            return NATAL_FOCUS
        user_data["natal_focus"] = update.message.text.strip() or "общий"
        await _delete_user_message(update)
    return await _review_steps(update, context, user_data)


def _check_local_time(birth: BirthInput) -> None:
    if birth.birth_place_timezone:
        resolve_local_birth_datetime(birth, birth.birth_place_timezone)


async def _review_steps(update: Update, context: ContextTypes.DEFAULT_TYPE, user_data: dict) -> str:
    try:
        birth_input = _birth_input_from_steps(user_data)
        _check_local_time(birth_input)
    except BirthTimeParseError as exc:
        user_data["natal_editing"] = True
        await _show_flow_prompt(update, context, str(exc), reply_markup=_time_picker_keyboard(user_data))
        return NATAL_TIME_VALUE
    except BirthInputParseError as exc:
        user_data["natal_editing"] = True
        await _show_flow_prompt(update, context, str(exc), reply_markup=_date_picker_keyboard(user_data))
        return NATAL_DATE
    except GeocodingError as exc:
        user_data["natal_editing"] = True
        await _show_flow_prompt(update, context, str(exc), reply_markup=_time_precision_keyboard())
        return NATAL_TIME_PRECISION
    user_data.pop("natal_editing", None)
    user_data["natal_birth_input"] = birth_input
    await _show_flow_prompt(
        update, context, _confirmation_text(birth_input), reply_markup=_confirm_keyboard(birth_input.report_type)
    )
    return NATAL_CONFIRM


async def _edit_step(update: Update, context: ContextTypes.DEFAULT_TYPE, user_data: dict, action: str) -> str:
    user_data.pop("natal_birth_input", None)
    user_data["natal_editing"] = True
    if action == "date":
        previous = date.fromisoformat(normalize_birth_date(user_data.pop("natal_date")))
        user_data.update(
            natal_date_day=previous.day,
            natal_date_month=previous.month,
            natal_date_year=previous.year,
            natal_date_picker_view="day",
        )
        await _show_date_picker(update, context)
        return NATAL_DATE
    if action == "time":
        user_data.pop("natal_time_value", None)
        user_data.pop("natal_time_precision", None)
        await _show_flow_prompt(update, context, "Время рождения известно?", reply_markup=_time_precision_keyboard())
        return NATAL_TIME_PRECISION
    if action == "place":
        for key in ("natal_country_code", "natal_country", "natal_place", "natal_place_data"):
            user_data.pop(key, None)
        await _show_flow_prompt(update, context, "Страна рождения?", reply_markup=_country_entry_keyboard())
        return NATAL_COUNTRY
    await _show_flow_prompt(update, context, "Что выделить в разборе?", reply_markup=_focus_keyboard())
    return NATAL_FOCUS


async def on_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = await editable_callback(update)
    if not query:
        return NATAL_CONFIRM
    await query.answer()
    user_data = context.user_data
    action = callback_argument(query)
    if action == "cancel":
        clear_natal_user_data(user_data)
        await query.edit_message_text("Отменено.")
        return ConversationHandler.END
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None or getattr(chat, "type", "private") != "private":
        return NATAL_CONFIRM
    birth_input = user_data.get("natal_birth_input") if user_data is not None else None
    if user_data is None or not isinstance(birth_input, BirthInput):
        await query.edit_message_text("Данные не найдены. Запустите /natal заново.")
        return ConversationHandler.END
    epoch = user_data.get("natal_memory_epoch")
    if type(epoch) is not int:
        clear_natal_user_data(user_data)
        await query.edit_message_text("Данные устарели. Запустите /natal заново.")
        return ConversationHandler.END
    if action != "yes":
        if "natal_date" in user_data and action in _edit_choices(birth_input.report_type):
            return await _edit_step(update, context, user_data, action)
        return NATAL_CONFIRM
    await _show_flow_prompt(update, context, "Готовлю разбор…")
    webhook_url = _webapp_base_url()
    try:
        from app.repos.memory_consent import is_private_data_snapshot_current, private_data_lease

        user_id = user.id
        async with private_data_lease(user_id, epoch, purpose="natal:delivery", require_ltm=False) as current:
            if not current:
                raise NatalAccessRevoked("Natal input account generation is no longer current.")
            report = await create_natal_report(
                birth_input=birth_input,
                user_id=user_id,
                chat_id=chat.id,
                webhook_url=webhook_url,
                expected_epoch=epoch,
            )
            if not await is_private_data_snapshot_current(user_id, epoch, require_ltm=False):
                raise NatalAccessRevoked("Natal delivery account generation is no longer current.")
            await _send_natal_result_card(update, context, report, birth_input, expected_epoch=epoch)
            await _show_flow_prompt(update, context, "Готово. Ссылка на разбор — в сообщении ниже.")
    except Exception as exc:
        logger.warning("Natal report failed type=%s", type(exc).__name__)
        await _show_flow_prompt(
            update, context, "Не удалось подготовить разбор. Запустите /natal и попробуйте ещё раз."
        )
    finally:
        clear_natal_user_data(user_data)
    return ConversationHandler.END


async def on_input_hint(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    query = update.callback_query
    if not query:
        return NATAL_DATE
    await query.answer("Введите значение сообщением. Я удалю его после обработки.")
    target = callback_argument(query)
    if target == "country":
        return NATAL_COUNTRY
    if target == "city":
        return NATAL_PLACE
    if target == "time":
        return NATAL_TIME_VALUE
    return NATAL_DATE


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | str:
    clear_natal_user_data(context.user_data)
    if update.message:
        await update.message.reply_text("Отменено.")
    return ConversationHandler.END


async def _show_flow_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    user_data = context.user_data
    text = _format_flow_prompt(user_data, text)
    query = getattr(update, "callback_query", None)
    if query:
        await query.edit_message_text(text, reply_markup=reply_markup)
        if query.message and user_data is not None and "natal_flow_message" not in user_data:
            user_data["natal_flow_message"] = query.message
        return

    flow_message = user_data.get("natal_flow_message") if user_data is not None else None
    if flow_message is not None and hasattr(flow_message, "edit_text"):
        await flow_message.edit_text(text, reply_markup=reply_markup)
        return

    if update.message:
        flow_message = await update.message.reply_text(text, reply_markup=reply_markup)
        if user_data is not None:
            user_data["natal_flow_message"] = flow_message


async def _delete_user_message(update: Update) -> None:
    message = getattr(update, "message", None)
    if message is None or not hasattr(message, "delete"):
        return
    try:
        await message.delete()
    except Exception as exc:
        logger.debug("natal flow could not delete user input type=%s", type(exc).__name__)


async def _get_natal_cover_photo(*, force_upload: bool = False) -> str | InputFile | None:
    global _natal_cover_file_id_cache  # noqa: PLW0603
    if not force_upload:
        if not _natal_cover_file_id_cache:
            from app.repos.settings_repo import get_global_setting

            _natal_cover_file_id_cache = await get_global_setting(_NATAL_COVER_FILE_ID_KEY, "")
        if _natal_cover_file_id_cache:
            return _natal_cover_file_id_cache
    if not _NATAL_COVER_PATH.exists():
        return None
    return InputFile(_NATAL_COVER_PATH.read_bytes(), filename=_NATAL_COVER_PATH.name)


async def _remember_natal_cover_file_id(message: Any) -> None:
    global _natal_cover_file_id_cache  # noqa: PLW0603
    photos = getattr(message, "photo", None) or []
    if not photos:
        return
    file_id = getattr(photos[-1], "file_id", "")
    if not file_id or file_id == _natal_cover_file_id_cache:
        return
    from app.repos.settings_repo import set_global_setting

    _natal_cover_file_id_cache = file_id
    await set_global_setting(_NATAL_COVER_FILE_ID_KEY, file_id)


async def _send_natal_result_card(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    report,
    birth_input: BirthInput,
    *,
    expected_epoch: int | None = None,
) -> None:
    from app.repos.memory_consent import is_private_data_snapshot_current

    user = update.effective_user

    async def check_generation() -> None:
        if expected_epoch is not None and (
            user is None or not await is_private_data_snapshot_current(user.id, expected_epoch, require_ltm=False)
        ):
            raise NatalAccessRevoked("Natal delivery account generation is no longer current.")

    caption = _result_caption(report, birth_input)
    keyboard = _result_keyboard(report)
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    bot = getattr(context, "bot", None)
    cover = await _get_natal_cover_photo()
    await check_generation()

    if bot is not None and chat_id is not None and cover is not None:
        try:
            message = await bot.send_photo(
                chat_id=chat_id,
                photo=cover,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            await _remember_natal_cover_file_id(message)
            return
        except (OSError, TelegramError) as exc:
            logger.warning("natal result cover send failed type=%s", type(exc).__name__)

    if bot is not None and chat_id is not None:
        await check_generation()
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return

    query = getattr(update, "callback_query", None)
    if query and query.message:
        await query.message.reply_text(
            caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )


def _result_caption(report: NatalReport, birth_input: BirthInput) -> str:
    chart = report.chart
    kind = birth_input.report_type
    lines = [f"<b>{_report_ready_heading(kind)}</b>"]
    focus = _FOCUS_RESULT_LABELS.get(birth_input.focus, "общий разбор")
    lines.append(f"Тема · {focus}")
    if kind != ReportType.DESTINY_MATRIX:
        points = [
            f"{planet.label} — {sign_label(chart, planet)}" for planet in chart.planets if planet.key in {"sun", "moon"}
        ]
        if points:
            lines.append("")
            lines.extend(html.escape(point) for point in points)
    if kind != ReportType.NATAL and chart.destiny_matrix:
        center = next((p for p in chart.destiny_matrix.positions if p.key == "center"), None)
        if center:
            lines.extend(["", f"Центр матрицы — {center.arcana} · {html.escape(center.arcana_label)}"])
    note = _precision_note(birth_input)
    if note:
        lines.extend(["", note])
    instructions = {
        ReportType.NATAL: "Выберите планету на круге, чтобы прочитать о её положении.",
        ReportType.DESTINY_MATRIX: "Нажмите на число в матрице, чтобы узнать его значение.",
        ReportType.COMBINED: "Переключайтесь между картой и матрицей. Выберите планету или число, чтобы открыть пояснение.",
    }
    lines.extend(["", instructions[kind]])
    return "\n".join(lines)


def _precision_note(birth: BirthInput) -> str:
    if birth.report_type == ReportType.DESTINY_MATRIX:
        return ""
    if birth.time_precision == TimePrecision.UNKNOWN:
        return "Без точного времени берём местный полдень. Дома и Асцендент не показываем."
    if birth.time_precision == TimePrecision.RANGE:
        return "Берём середину интервала. Дома и Асцендент указаны приблизительно."
    if birth.time_precision == TimePrecision.APPROXIMATE:
        return "Время примерное, поэтому дома и Асцендент могут измениться."
    return ""


def _report_ready_heading(report_type: ReportType) -> str:
    if report_type == ReportType.COMBINED:
        return "Натальная карта и матрица судьбы готовы"
    if report_type == ReportType.DESTINY_MATRIX:
        return "Матрица судьбы готова"
    return "Натальная карта готова"


def _result_keyboard(report) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    if report.hosted_url and _is_safe_button_url(report.hosted_url):
        rows.append([InlineKeyboardButton("Открыть полный разбор", web_app=WebAppInfo(url=report.hosted_url))])
    if report.telegraph_url and _is_safe_button_url(report.telegraph_url):
        rows.append([InlineKeyboardButton("Версия в Telegraph", url=report.telegraph_url)])
    if not rows:
        return None
    return InlineKeyboardMarkup(rows)


def _is_safe_button_url(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized.startswith(("https://", "http://localhost", "http://127.0.0.1"))


def _format_flow_prompt(user_data: dict | None, text: str) -> str:
    if not user_data or "natal_birth_input" in user_data:
        return text
    lines = [text]
    date_text = _draft_date_text(user_data)
    if date_text != "-":
        lines.extend(["", f"Дата · {date_text}"])
    if not _is_matrix_only_flow(user_data):
        precision = user_data.get("natal_time_precision")
        if isinstance(precision, TimePrecision):
            time_text = _TIME_PRECISION_RESULT_LABELS[precision]
            if value := user_data.get("natal_time_value"):
                time_text += f", {value}"
            lines.append(f"Время · {time_text}")
        if place := user_data.get("natal_place"):
            lines.append(f"Место · {place}")
    if user_data.get("natal_report_type") is not None or date_text != "-":
        lines.extend(["", "Сообщения с данными рождения я по возможности удаляю после обработки."])
    return "\n".join(lines)


async def on_start_during_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """End natal input before a start link opens another private flow."""
    from app.handlers.commands import start_command

    clear_natal_user_data(context.user_data)
    await start_command(update, context)
    return ConversationHandler.END


async def on_compatibility_tarot_during_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Keep natal input until a valid compatibility result successfully opens tarot."""
    from app.handlers.compatibility import compatibility_tarot_callback

    if await compatibility_tarot_callback(update, context):
        clear_natal_user_data(context.user_data)
        return ConversationHandler.END
    return None


async def on_tarot_during_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    from app.handlers.cmd_tarot import tarot_command

    if await tarot_command(update, context):
        clear_natal_user_data(context.user_data)
        return ConversationHandler.END
    return None


async def on_horoscope_during_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from app.handlers.horoscope_subscription import horoscope_settings_command

    await horoscope_settings_command(update, context)
    clear_natal_user_data(context.user_data)
    return ConversationHandler.END


def build_natal_chart_handler() -> ConversationHandler:
    private_text = filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND
    menu_switches: list[BaseHandler[Update, ContextTypes.DEFAULT_TYPE, Any]] = [
        MessageHandler(
            filters.UpdateType.MESSAGE
            & filters.ChatType.PRIVATE
            & filters.TEXT
            & filters.Regex(COMPATIBILITY_ENTRY_RE),
            on_compatibility_during_natal,
        ),
        MessageHandler(private_text & filters.Regex(TAROT_MENU_RE), on_tarot_during_natal),
        MessageHandler(private_text & filters.Regex(HOROSCOPE_MENU_RE), on_horoscope_during_natal),
    ]
    with suppress_hybrid_conversation_handler_warning():
        return ConversationHandler(
            entry_points=[
                CommandHandler("natal", natal_command),
                MessageHandler(filters.TEXT & filters.Regex(NATAL_SLASH_ALIAS_RE), natal_command),
                MessageHandler(private_text & filters.Regex(NATAL_INTENT_RE), natal_command),
                CallbackQueryHandler(natal_command, pattern=r"^start_natal$"),
            ],
            states={
                NATAL_MODE: [*menu_switches, CallbackQueryHandler(on_mode, pattern=r"^natal_mode:")],
                NATAL_TABLE: [*menu_switches, MessageHandler(filters.TEXT & ~filters.COMMAND, on_table_input)],
                NATAL_DATE: [
                    *menu_switches,
                    CallbackQueryHandler(on_date_picker, pattern=r"^natal_date:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_date),
                ],
                NATAL_TIME_PRECISION: [
                    *menu_switches,
                    CallbackQueryHandler(on_time_precision, pattern=r"^natal_time_precision:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_time_precision),
                ],
                NATAL_TIME_VALUE: [
                    *menu_switches,
                    CallbackQueryHandler(on_time_picker, pattern=r"^natal_time:"),
                    CallbackQueryHandler(on_input_hint, pattern=r"^natal_input:time$"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_time_value),
                ],
                NATAL_COUNTRY: [
                    *menu_switches,
                    CallbackQueryHandler(on_input_hint, pattern=r"^natal_input:country$"),
                    CallbackQueryHandler(on_country_selected, pattern=r"^natal_country:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_country),
                ],
                NATAL_PLACE: [
                    *menu_switches,
                    CallbackQueryHandler(on_input_hint, pattern=r"^natal_input:city$"),
                    CallbackQueryHandler(on_place_missing, pattern=r"^natal_place_missing$"),
                    CallbackQueryHandler(on_place_selected, pattern=r"^natal_place:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_place),
                ],
                NATAL_FOCUS: [
                    *menu_switches,
                    CallbackQueryHandler(on_focus, pattern=r"^natal_focus:"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, on_focus),
                ],
                NATAL_CONFIRM: [*menu_switches, CallbackQueryHandler(on_confirm, pattern=r"^natal_confirm:")],
            },
            fallbacks=[
                CommandHandler("compatibility", on_compatibility_during_natal),
                CallbackQueryHandler(on_compatibility_during_natal, pattern=r"^compat_(?:pick:|pair:|dates:|menu$)"),
                CommandHandler("cancel", cancel),
                CommandHandler("start", on_start_during_natal),
                CallbackQueryHandler(on_compatibility_tarot_during_natal, pattern=r"^compat_tarot:[0-9a-f]{16}$"),
                CommandHandler("tarot", on_tarot_during_natal),
                MessageHandler(filters.TEXT & filters.Regex(r"(?i)^/(?:таро|расклад)(?:\s+|$)"), on_tarot_during_natal),
                CallbackQueryHandler(on_tarot_during_natal, pattern=r"^start_tarot$"),
            ],
            allow_reentry=True,
            per_user=True,
            per_chat=True,
            per_message=False,
            name="natal_chart",
            persistent=False,
        )


async def on_compatibility_during_natal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    from app.handlers.compatibility_menu import compatibility_command, compatibility_menu_callback

    callback = compatibility_menu_callback if update.callback_query else compatibility_command
    if await callback(update, context):
        clear_natal_user_data(context.user_data)
        return ConversationHandler.END
    return None


def clear_natal_user_data(user_data: dict | None) -> None:
    if user_data is None:
        return
    for key in list(user_data):
        if key in _NATAL_KEYS:
            user_data.pop(key, None)


def _natal_reports_enabled_for_handler() -> bool:
    from app.config import settings

    return bool(getattr(settings, "NATAL_REPORTS_ENABLED", False))


def _choice_rows(
    prefix: str,
    choices: Iterable[tuple[str | int, str]],
    width: int,
    *,
    selected: object = None,
) -> list[list[InlineKeyboardButton]]:
    buttons = (
        InlineKeyboardButton(
            f"[{label}]" if selected is not None and selected == key else label, callback_data=f"{prefix}:{key}"
        )
        for key, label in choices
    )
    return [list(row) for row in batched(buttons, width, strict=False)]


def _mode_keyboard() -> InlineKeyboardMarkup:
    rows = _choice_rows("natal_mode", (("choose", "Заполнить пошагово"), ("cancel", "Отмена")), 1)
    webapp_url = _natal_form_webapp_url()
    if webapp_url:
        rows.insert(0, [InlineKeyboardButton("Заполнить в приложении", web_app=WebAppInfo(url=webapp_url))])
    return InlineKeyboardMarkup(rows)


def _format_keyboard() -> InlineKeyboardMarkup:
    choices = (
        ("combined", "Карта и матрица"),
        ("step", "Натальная карта"),
        ("matrix", "Матрица судьбы"),
        ("cancel", "Отмена"),
    )
    return InlineKeyboardMarkup(_choice_rows("natal_mode", choices, 1))


def _natal_form_webapp_url() -> str:
    base = _webapp_base_url()
    if not base.startswith("https://"):
        return ""
    return f"{base}/webapp/natal-form"


def _webapp_base_url() -> str:
    from app.config import settings

    base = getattr(settings, "WEBAPP_BASE_URL", "").strip().rstrip("/")
    if base:
        return base
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    return webhook_url.split("/webhook", 1)[0].rstrip("/")


def _edit_choices(report_type: ReportType) -> dict[str, str]:
    if report_type == ReportType.DESTINY_MATRIX:
        return {"date": "Изменить дату", "focus": "Изменить тему"}
    return {"date": "Изменить дату", "time": "Время", "place": "Место", "focus": "Тему"}


def _confirm_keyboard(report_type: ReportType | None = None) -> InlineKeyboardMarkup:
    rows = _choice_rows("natal_confirm", (("yes", "Создать разбор"),), 1)
    if report_type is not None:
        rows.extend(_choice_rows("natal_confirm", _edit_choices(report_type).items(), 2))
    rows.append([InlineKeyboardButton("Отмена", callback_data="natal_confirm:cancel")])
    return InlineKeyboardMarkup(rows)


def _time_precision_keyboard() -> InlineKeyboardMarkup:
    choices = (("exact", "Точное"), ("approximate", "Примерное"), ("range", "Диапазон"), ("unknown", "Не знаю"))
    return InlineKeyboardMarkup(_choice_rows("natal_time_precision", choices, 2))


async def _show_time_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_data = context.user_data
    if user_data is None:
        return
    await _show_flow_prompt(
        update,
        context,
        "Выберите время рождения кнопками или введите его в формате ЧЧ:ММ.",
        reply_markup=_time_picker_keyboard(user_data),
    )


def _time_picker_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    view = "minute" if str(user_data.get("natal_time_picker_view") or "hour") == "minute" else "hour"
    rows: list[list[InlineKeyboardButton]] = []
    if user_data.get("natal_time_precision") == TimePrecision.RANGE:
        target = _time_range_target(user_data)
        targets = (
            (key, _time_target_label(key, label, target, user_data)) for key, label in (("start", "С"), ("end", "До"))
        )
        rows.extend(_choice_rows("natal_time:target", targets, 2))
    headers = ((key, f">{label}" if key == view else label) for key, label in (("hour", "Час"), ("minute", "Минуты")))
    rows.extend(_choice_rows("natal_time:view", headers, 2))
    if view == "minute":
        start = 30 if user_data.get("natal_time_minute_page") == 30 else 0
        values = range(start, start + 30)
    else:
        values = range(24)
    choices = ((n, f"{n:02d}") for n in values)
    rows.extend(_choice_rows(f"natal_time:{view}", choices, 6, selected=_selected_time_part(user_data, view)))
    if view == "minute":
        rows.extend(_choice_rows("natal_time:minute_page", ((0, "00-29"), (30, "30-59")), 2))
    time_value = _selected_time_value_from_picker(user_data)
    if time_value:
        rows.append([InlineKeyboardButton(f"Далее: {time_value}", callback_data="natal_time:done")])
    else:
        rows.append([InlineKeyboardButton("Выберите время", callback_data="natal_time:noop")])
    return InlineKeyboardMarkup(rows)


def _time_target_label(target: str, label: str, selected: str, user_data: dict) -> str:
    prefix = ">" if target == selected else ""
    value = _time_range_part_value(user_data, target) or "--:--"
    return f"{prefix}{label}: {value}"


def _set_time_picker_part(user_data: dict, part: str, value: int | None) -> None:
    if value is None:
        return
    if part == "hour" and not 0 <= value <= 23:
        return
    if part == "minute" and not 0 <= value <= 59:
        return
    precision = user_data.get("natal_time_precision")
    if precision == TimePrecision.RANGE:
        target = _time_range_target(user_data)
        user_data[f"natal_time_range_{target}_{part}"] = value
        if _time_range_part_value(user_data, target) and target == "start":
            user_data["natal_time_range_target"] = "end"
        return
    user_data[f"natal_time_{part}"] = value


def _selected_time_part(user_data: dict, part: str) -> int | None:
    precision = user_data.get("natal_time_precision")
    if precision == TimePrecision.RANGE:
        value = user_data.get(f"natal_time_range_{_time_range_target(user_data)}_{part}")
    else:
        value = user_data.get(f"natal_time_{part}")
    return value if isinstance(value, int) else None


def _selected_time_value_from_picker(user_data: dict) -> str | None:
    if user_data.get("natal_time_precision") == TimePrecision.RANGE:
        start = _time_range_part_value(user_data, "start")
        end = _time_range_part_value(user_data, "end")
        if not start or not end:
            return None
        if _time_to_minutes(end) <= _time_to_minutes(start):
            return None
        return f"{start}-{end}"
    hour = user_data.get("natal_time_hour")
    minute = user_data.get("natal_time_minute")
    if not isinstance(hour, int) or not isinstance(minute, int):
        return None
    return f"{hour:02d}:{minute:02d}"


def _time_range_part_value(user_data: dict, target: str) -> str | None:
    hour = user_data.get(f"natal_time_range_{target}_hour")
    minute = user_data.get(f"natal_time_range_{target}_minute")
    if not isinstance(hour, int) or not isinstance(minute, int):
        return None
    return f"{hour:02d}:{minute:02d}"


def _time_range_target(user_data: dict) -> str:
    target = str(user_data.get("natal_time_range_target") or "start")
    return target if target in {"start", "end"} else "start"


def _time_to_minutes(value: str) -> int:
    hour, minute = value.split(":", 1)
    return int(hour) * 60 + int(minute)


def _focus_keyboard() -> InlineKeyboardMarkup:
    choices = ((key, label.capitalize()) for key, label in _FOCUS_LABELS.items())
    return InlineKeyboardMarkup(_choice_rows("natal_focus", choices, 2))


async def _show_date_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_data = context.user_data
    if user_data is None:
        return
    await _show_flow_prompt(
        update,
        context,
        "Выберите дату рождения кнопками или введите её в формате ДД.ММ.ГГГГ.",
        reply_markup=_date_picker_keyboard(user_data),
    )


def _date_picker_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    view = str(user_data.get("natal_date_picker_view") or _next_missing_date_part(user_data))
    if view not in {"day", "month", "year"}:
        view = "day"
    parts = (("day", "День"), ("month", "Месяц"), ("year", "Год"))
    rows = _choice_rows(
        "natal_date:view", ((key, _date_part_label(key, label, user_data, view)) for key, label in parts), 3
    )
    if view == "year":
        rows.extend(_date_picker_year_rows(user_data))
    elif view == "month":
        rows.extend(
            _choice_rows(
                "natal_date:month", _RU_MONTHS_NOMINATIVE.items(), 3, selected=user_data.get("natal_date_month")
            )
        )
    else:
        days = ((day, str(day)) for day in range(1, _max_selectable_day(user_data) + 1))
        rows.extend(_choice_rows("natal_date:day", days, 7, selected=user_data.get("natal_date_day")))
    selected = _selected_date_from_picker(user_data)
    if selected is None:
        rows.append([InlineKeyboardButton("Выберите день, месяц и год", callback_data="natal_date:noop")])
    else:
        label = _format_birth_date_for_confirmation(selected.isoformat())
        rows.append([InlineKeyboardButton(f"Далее: {label}", callback_data="natal_date:done")])
    return InlineKeyboardMarkup(rows)


def _date_part_label(part: str, label: str, user_data: dict, view: str) -> str:
    prefix = ">" if view == part else ""
    if part == "day":
        value = user_data.get("natal_date_day")
    elif part == "month":
        month = user_data.get("natal_date_month")
        value = _RU_MONTHS_NOMINATIVE.get(month) if isinstance(month, int) else None
    else:
        value = user_data.get("natal_date_year")
    return f"{prefix}{label}: {value or '-'}"


def _date_picker_year_rows(user_data: dict) -> list[list[InlineKeyboardButton]]:
    start = _year_page_start(user_data.get("natal_date_year_page"))
    end = min(start + _DATE_PICKER_YEAR_PAGE_SIZE - 1, _date_picker_year_max())
    years = ((year, str(year)) for year in range(start, end + 1))
    rows = _choice_rows("natal_date:year", years, 5, selected=user_data.get("natal_date_year"))
    pages = []
    if start > _DATE_PICKER_YEAR_MIN:
        prev_start = max(_DATE_PICKER_YEAR_MIN, start - _DATE_PICKER_YEAR_PAGE_SIZE)
        pages.append((prev_start, f"< {prev_start}-{prev_start + _DATE_PICKER_YEAR_PAGE_SIZE - 1}"))
    if end < _date_picker_year_max():
        next_start = start + _DATE_PICKER_YEAR_PAGE_SIZE
        next_end = min(next_start + _DATE_PICKER_YEAR_PAGE_SIZE - 1, _date_picker_year_max())
        pages.append((next_start, f"{next_start}-{next_end} >"))
    rows.extend(_choice_rows("natal_date:year_page", pages, 2))
    return rows


def _year_page_start(value: object) -> int:
    year = value if isinstance(value, int) else _DATE_PICKER_DEFAULT_YEAR_PAGE
    return max(_DATE_PICKER_YEAR_MIN, min(year, _date_picker_year_max()))


def _date_picker_year_max() -> int:
    return date.today().year


def _selected_date_from_picker(user_data: dict) -> date | None:
    day = user_data.get("natal_date_day")
    month = user_data.get("natal_date_month")
    year = user_data.get("natal_date_year")
    if not isinstance(day, int) or not isinstance(month, int) or not isinstance(year, int):
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _drop_invalid_selected_day(user_data: dict) -> None:
    day = user_data.get("natal_date_day")
    if isinstance(day, int) and day > _max_selectable_day(user_data):
        user_data.pop("natal_date_day", None)


def _max_selectable_day(user_data: dict) -> int:
    month = user_data.get("natal_date_month")
    year = user_data.get("natal_date_year")
    if not isinstance(month, int) or not 1 <= month <= 12:
        return 31
    if not isinstance(year, int):
        year = 2000
    return monthrange(year, month)[1]


def _next_missing_date_part(user_data: dict) -> str:
    if not isinstance(user_data.get("natal_date_day"), int):
        return "day"
    if not isinstance(user_data.get("natal_date_month"), int):
        return "month"
    if not isinstance(user_data.get("natal_date_year"), int):
        return "year"
    return "day"


def _safe_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _draft_date_text(user_data: dict) -> str:
    value = user_data.get("natal_date")
    if isinstance(value, str) and value:
        return _format_birth_date_for_confirmation(value)
    day = user_data.get("natal_date_day")
    month = user_data.get("natal_date_month")
    year = user_data.get("natal_date_year")
    if not any(isinstance(part, int) for part in (day, month, year)):
        return "-"
    day_text = str(day) if isinstance(day, int) else "-"
    month_text = _RU_MONTHS_NOMINATIVE.get(month, "-") if isinstance(month, int) else "-"
    year_text = str(year) if isinstance(year, int) else "-"
    return f"день {day_text}, месяц {month_text}, год {year_text}"


def _country_entry_keyboard() -> InlineKeyboardMarkup:
    places = city_catalog.NATAL_PLACE_SHORTCUTS.items()
    rows = [[InlineKeyboardButton(label, callback_data=f"natal_country:{code}") for code, (label, _) in places]]
    rows.append([InlineKeyboardButton("Введите другую страну сообщением", callback_data="natal_input:country")])
    return InlineKeyboardMarkup(rows)


def _place_entry_keyboard(country_code: object) -> InlineKeyboardMarkup:
    cities = city_catalog.fixed_city_shortcuts(country_code) if isinstance(country_code, str) else ()
    rows = [[InlineKeyboardButton(label, callback_data=f"natal_place:{city.geoname_id}")] for label, city in cities]
    rows.append([InlineKeyboardButton("Введите другой город сообщением", callback_data="natal_input:city")])
    return InlineKeyboardMarkup(rows)


def _input_keyboard(target: str) -> InlineKeyboardMarkup:
    labels = {
        "date": "Введите дату сообщением",
        "time": "Введите время сообщением",
        "country": "Введите страну сообщением",
        "city": "Введите город сообщением",
    }
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(labels.get(target, "Введите сообщением"), callback_data=f"natal_input:{target}")]]
    )


def _country_keyboard(countries: list[CountryRecord]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_choice_rows("natal_country", ((c.code, c.display_name) for c in countries), 1))


def _city_keyboard(cities: list[CityRecord]) -> InlineKeyboardMarkup:
    rows = _choice_rows("natal_place", ((c.geoname_id, _city_button_text(c)) for c in cities), 1)
    rows.append([InlineKeyboardButton("Нет в списке", callback_data="natal_place_missing")])
    return InlineKeyboardMarkup(rows)


def _city_button_text(city: CityRecord) -> str:
    return f"{city.display_name} · {city.timezone}"


def _city_payload(city: CityRecord) -> dict[str, object]:
    return {
        "geoname_id": city.geoname_id,
        "display_name": city.display_name,
        "latitude": city.latitude,
        "longitude": city.longitude,
        "timezone": city.timezone,
    }


def _birth_input_with_local_city(birth_input: BirthInput) -> BirthInput | None:
    city = None
    for query in _local_city_queries(birth_input.birth_place):
        matches = search_cities(query, limit=1, country_code=birth_input.birth_place_country_code)
        if matches:
            city = matches[0]
            break
    if city is None:
        return None
    return birth_input.model_copy(
        update={
            "birth_place_geoname_id": city.geoname_id,
            "birth_place_latitude": city.latitude,
            "birth_place_longitude": city.longitude,
            "birth_place_timezone": city.timezone,
            "birth_place_display_name": city.display_name,
        }
    )


def _local_city_queries(place: str) -> list[str]:
    query = place.strip()
    if not query:
        return []
    queries = [query]
    comma_prefix = query.split(",", 1)[0].strip()
    if comma_prefix and comma_prefix != query:
        queries.append(comma_prefix)
    return queries


def _confirmation_text(birth_input: BirthInput) -> str:
    titles = {
        ReportType.NATAL: "Натальная карта",
        ReportType.COMBINED: "Натальная карта и матрица судьбы",
        ReportType.DESTINY_MATRIX: "Матрица судьбы",
    }
    lines = [
        "Проверьте данные",
        "",
        titles[birth_input.report_type],
        f"Дата · {_format_birth_date_for_confirmation(birth_input.birth_date)}",
    ]
    if birth_input.report_type != ReportType.DESTINY_MATRIX:
        time_text = birth_input.birth_time or "время неизвестно"
        if birth_input.time_precision == TimePrecision.RANGE:
            time_text = f"{birth_input.birth_time_range_start}–{birth_input.birth_time_range_end}"
        elif birth_input.time_precision == TimePrecision.APPROXIMATE:
            time_text = f"около {time_text}"
        lines.extend(
            [f"Время · {time_text}", f"Место · {birth_input.birth_place_display_name or birth_input.birth_place}"]
        )
    focus = _FOCUS_RESULT_LABELS.get(birth_input.focus, "общий разбор")
    lines.append(f"Тема · {focus}")
    if note := _precision_note(birth_input):
        lines.extend(["", note])
    return "\n".join(lines)


def _format_birth_date_for_confirmation(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return value
    dotted = parsed.strftime("%d.%m.%Y")
    month_name = _RU_MONTHS_GENITIVE.get(parsed.month, parsed.strftime("%m"))
    return f"{dotted} ({parsed.day} {month_name} {parsed.year})"


def _birth_input_from_steps(user_data: dict) -> BirthInput:
    birth_date = normalize_birth_date(str(user_data.get("natal_date") or ""))
    focus = normalize_focus(str(user_data.get("natal_focus") or "general"))
    if _is_matrix_only_flow(user_data):
        return BirthInput(
            birth_date=birth_date,
            time_precision=TimePrecision.UNKNOWN,
            focus=focus,
            report_type=ReportType.DESTINY_MATRIX,
        )
    precision = user_data.get("natal_time_precision", TimePrecision.UNKNOWN)
    single, start, end = parse_birth_time(precision, str(user_data.get("natal_time_value") or ""))
    city = user_data.get("natal_place_data") or {}
    return BirthInput(
        birth_date=birth_date,
        time_precision=precision,
        birth_time=single,
        birth_time_range_start=start,
        birth_time_range_end=end,
        birth_place=str(user_data.get("natal_place") or ""),
        birth_place_country_code=user_data.get("natal_country_code"),
        birth_place_geoname_id=city.get("geoname_id"),
        birth_place_latitude=city.get("latitude"),
        birth_place_longitude=city.get("longitude"),
        birth_place_timezone=city.get("timezone"),
        birth_place_display_name=city.get("display_name"),
        focus=focus,
        report_type=user_data.get("natal_report_type", ReportType.NATAL),
    )


def _is_matrix_only_flow(user_data: dict) -> bool:
    return user_data.get("natal_report_type") == ReportType.DESTINY_MATRIX
