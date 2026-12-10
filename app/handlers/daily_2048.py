from __future__ import annotations

import asyncio
import html
import logging
from datetime import UTC, datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import settings
from app.games import daily_entry_keyboard as entry
from app.games.daily_2048_telegram import _get_cover_photo, _remember_cover_file_id
from app.games.daily_telegram_delivery import is_unreachable_chat_error, retire_unreachable_daily_recipient
from app.repos import crocodile_daily as daily_delivery_repo
from app.repos import daily_2048 as repo
from app.utils.decorators import safe_handler

logger = logging.getLogger(__name__)


def daily2048_game_url() -> str:
    return entry.game_url(getattr(settings, "WEBAPP_BASE_URL", ""), "/webapp/daily2048")


def daily2048_play_button(label: str = "Открыть 2048") -> InlineKeyboardButton:
    return entry.play_button(label, getattr(settings, "MINIAPP_SHORT_NAME", ""), "daily2048", daily2048_game_url)


def daily2048_entry_keyboard(*, include_subscribe: bool = True) -> InlineKeyboardMarkup:
    return entry.keyboard(daily2048_play_button("Открыть 2048"), "2048", include_subscribe=include_subscribe)


def _entry_caption(puzzle_date) -> str:
    return (
        f"🎲 <b>Daily 2048 Sprint</b> · <code>{puzzle_date.isoformat()}</code>\n\n"
        "Цель дня видна прямо в игре: собери плитку с нужным числом или достигни заданной суммы всех плиток на поле. "
        "Старайся решить задачу быстрее и за меньшее число ходов. "
        "Первое решение фиксируется в рекорды дня; дальше можно играть без записи в таблицу."
    )


async def send_daily2048_entry(
    bot,
    user_id: int,
    puzzle_date,
    *,
    include_subscribe: bool = False,
    reply_to_message_id: int | None = None,
    mark_delivered: bool = True,
) -> None:
    puzzle = await repo.ensure_puzzle(puzzle_date)
    if puzzle.status != "ready":
        await bot.send_message(
            chat_id=user_id, text="Сегодня игра Daily 2048 недоступна. Выберите другую игру или вернитесь позже."
        )
        return
    caption = _entry_caption(puzzle_date)
    keyboard = daily2048_entry_keyboard(include_subscribe=include_subscribe)
    send_kwargs = {
        "chat_id": user_id,
        "photo": await _get_cover_photo(),
        "caption": caption,
        "parse_mode": ParseMode.HTML,
        "reply_markup": keyboard,
    }
    if reply_to_message_id is not None:
        send_kwargs["reply_to_message_id"] = reply_to_message_id
    try:
        message = await bot.send_photo(**send_kwargs)
    except (OSError, TelegramError) as exc:
        if is_unreachable_chat_error(exc):
            raise
        logger.warning("daily 2048 cover prompt failed user=%s: %s", user_id, exc)
        fallback_kwargs = {
            "chat_id": user_id,
            "text": caption,
            "parse_mode": ParseMode.HTML,
            "reply_markup": keyboard,
        }
        if reply_to_message_id is not None:
            fallback_kwargs["reply_to_message_id"] = reply_to_message_id
        message = await bot.send_message(**fallback_kwargs)
    else:
        await _remember_cover_file_id(message)
    await repo.register_prompt_message(
        user_id=user_id, puzzle_date=puzzle_date, chat_id=message.chat_id, message_id=message.message_id
    )
    if mark_delivered:
        pref = await daily_delivery_repo.get_preference(user_id)
        await daily_delivery_repo.mark_daily_sent(
            user_id,
            puzzle_date,
            timezone=(pref or {}).get("timezone"),
        )


async def send_discovery_intro(bot, user_id: int) -> bool:
    text = (
        "🎲 <b>Новая daily-игра: 2048 Sprint</b>\n\n"
        "Каждый день короткий 2048-челлендж на скорость. "
        "Собери цель дня за минимальное время и попади в таблицу месяца."
    )
    keyboard = daily2048_entry_keyboard(include_subscribe=True)
    try:
        message = await bot.send_photo(
            chat_id=user_id,
            photo=await _get_cover_photo(),
            caption=text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except (OSError, TelegramError) as exc:
        if is_unreachable_chat_error(exc):
            raise
        logger.warning("daily 2048 discovery cover failed user=%s: %s", user_id, exc)
        await bot.send_message(chat_id=user_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    else:
        await _remember_cover_file_id(message)
    await daily_delivery_repo.mark_discovery_sent(user_id)
    return True


@safe_handler("Не удалось открыть Daily 2048")
async def daily2048_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    from app.handlers.daily_crocodile import send_daily_menu_for_user

    await send_daily_menu_for_user(update, context, game_mode="2048")


async def check_daily_2048_jobs(context: ContextTypes.DEFAULT_TYPE, *, admin_mode: str | None = None) -> None:
    from app.games.daily_2048 import ensure_prepared_puzzles
    from app.handlers.daily_crocodile import is_daily_delivery_enabled

    now = datetime.now(tz=UTC)
    if admin_mode is None:
        admin_mode = await repo.get_active_daily_game_mode()
    try:
        await ensure_prepared_puzzles(
            now=now, days_ahead=repo.DAILY_2048_PREP_DAYS_AHEAD if admin_mode == "2048" else 1
        )
    except Exception as exc:
        logger.error("daily 2048: ensure_prepared_puzzles failed: %s", exc, exc_info=True)
        return

    today = repo.today_puzzle_date(now)
    puzzle = await repo.get_puzzle(today)
    if puzzle is None or puzzle.status != "ready":
        return
    if not await is_daily_delivery_enabled():
        logger.info("daily 2048 delivery disabled by daily delivery switch")
        return

    due_delivery = await daily_delivery_repo.get_due_deliveries(
        puzzle_date=today, now=now, game_mode="2048", default_game_mode=admin_mode
    )
    from app.broadcast_jobs import enqueue_scheduled

    if due_delivery:
        await enqueue_scheduled(
            channel="daily_challenge",
            user_ids=[int(item["user_id"]) for item in due_delivery],
            effective_date=today,
            variant="2048",
            mode="delivery",
        )
    discovery = await daily_delivery_repo.get_discovery_candidates(now=now) if admin_mode == "2048" else []
    if discovery:
        await enqueue_scheduled(
            channel="daily_challenge",
            user_ids=[int(item["user_id"]) for item in discovery],
            effective_date=today,
            variant="2048",
            mode="offer",
        )


async def monthly_champions_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    query = update.callback_query
    if not query or not query.data:
        return
    raw_month = query.data.rsplit(":", 1)[-1]
    try:
        year_s, month_s = raw_month.split("-", 1)
        year = int(year_s)
        month = int(month_s)
        if not 1 <= month <= 12:
            raise ValueError
    except ValueError:
        await query.answer("Некорректный месяц", show_alert=True)
        return

    champions = await repo.get_monthly_champions(year, month)
    await query.answer("Загружаю лучших за месяц")
    message = query.message
    reply_text = getattr(message, "reply_text", None)
    if not callable(reply_text):
        return
    lines = [f"🏆 <b>Лучшие игроки {month:02d}.{year}</b>", ""]
    if not champions:
        lines.append("Пока нет завершённых daily-результатов.")
    else:
        for item in champions:
            puzzle_date = item["puzzle_date"]
            name = html.escape((item.get("display_name") or "").strip())
            lines.append(
                f"{puzzle_date.strftime('%d.%m')} — <b>{name}</b>: "
                f"{int(item['final_score'])} очков · {int(item['moves'])} ходов"
            )
    await reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
