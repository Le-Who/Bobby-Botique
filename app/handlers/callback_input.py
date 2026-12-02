"""Incoming callbacks that operate on an editable Telegram menu."""

from contextlib import suppress

from telegram import CallbackQuery, MaybeInaccessibleMessage, Update
from telegram.error import TelegramError


def is_inaccessible_message(message: object) -> bool:
    return isinstance(message, MaybeInaccessibleMessage) and not message.is_accessible


async def editable_callback(update: Update) -> CallbackQuery | None:
    query = update.callback_query
    if query is not None and is_inaccessible_message(getattr(query, "message", None)):
        with suppress(TelegramError):
            await query.answer()
        return None
    return query


def callback_argument(query: CallbackQuery) -> str:
    data = query.data
    return data.partition(":")[2] if isinstance(data, str) else ""


def callback_integer(value: str, *, minimum: int = 1) -> int | None:
    if not (value.isascii() and value.isdecimal() and len(value) <= 19):
        return None
    number = int(value)
    return number if minimum <= number <= 2**63 - 1 else None
