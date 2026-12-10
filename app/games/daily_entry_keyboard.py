"""Shared Telegram entry buttons for daily games."""

import os
from collections.abc import Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def game_url(configured_base: str, route: str) -> str:
    base = configured_base.strip().rstrip("/")
    if not base:
        base = os.environ.get("WEBHOOK_URL", "").strip().partition("/webhook")[0].rstrip("/")
    return f"{base}{route}" if base else ""


def play_button(label: str, short_name: str, start: str, fallback: Callable[[], str]) -> InlineKeyboardButton:
    """Use a normal URL button so Telegram can also edit keyboards on inline messages."""
    from app.bot_instance import get_bot

    short_name = short_name.strip()
    bot = get_bot()
    username = getattr(bot, "username", "") if bot else ""
    if short_name and username:
        url = f"https://t.me/{username}/{short_name}?startapp={start}"
    else:
        url = fallback() or "https://t.me"
    return InlineKeyboardButton(label, url=url)


def keyboard(
    play: InlineKeyboardButton, mode: str, *, include_subscribe: bool, snooze: bool = False
) -> InlineKeyboardMarkup:
    rows = [[play], [InlineKeyboardButton("Выбрать другую игру", callback_data="dailycroc:choose")]]
    if include_subscribe:
        rows.append([InlineKeyboardButton("Получать каждый день", callback_data=f"dailycroc:subscribe:{mode}")])
    if snooze:
        rows.append([InlineKeyboardButton("Не напоминать 2 недели", callback_data="dailycroc:snooze")])
    return InlineKeyboardMarkup(rows)
