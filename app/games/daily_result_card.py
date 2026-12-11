from collections.abc import Awaitable, Callable
from typing import Any

from telegram import InlineKeyboardMarkup, InputMediaPhoto
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError


class ResultCardEdit:
    def __init__(self, bot, prompt: dict[str, Any], text: str, keyboard: InlineKeyboardMarkup) -> None:
        self.bot = bot
        self.prompt = prompt
        self.text = text
        self.keyboard = keyboard

    async def text_edit(self) -> None:
        await self.bot.edit_message_text(
            chat_id=self.prompt["chat_id"],
            message_id=self.prompt["message_id"],
            text=self.text,
            parse_mode=ParseMode.HTML,
            reply_markup=self.keyboard,
            disable_web_page_preview=True,
        )

    async def text_quietly(self) -> bool:
        try:
            await self.text_edit()
        except TelegramError:
            return False
        return True

    async def media_edit(self, cover) -> None:
        await self.bot.edit_message_media(
            chat_id=self.prompt["chat_id"],
            message_id=self.prompt["message_id"],
            media=InputMediaPhoto(media=cover, caption=self.text, parse_mode=ParseMode.HTML),
            reply_markup=self.keyboard,
        )

    async def with_recovery(self, operation: Callable[[], Awaitable[None]]) -> bool:
        try:
            await operation()
        except BadRequest as exc:
            reason = str(exc).lower()
            if "message is not modified" in reason:
                return True
            if "there is no text" in reason or "message to edit not found" in reason:
                return False
            return await self.text_quietly()
        except OSError, TelegramError:
            return False
        return True


async def send_new_result(bot, user_id: int, text: str, keyboard: InlineKeyboardMarkup, cover, remember) -> None:
    destination = {"chat_id": user_id, "parse_mode": ParseMode.HTML, "reply_markup": keyboard}
    if cover is not None:
        try:
            message = await bot.send_photo(photo=cover, caption=text, **destination)
            await remember(message)
            return
        except OSError, TelegramError:
            pass
    await bot.send_message(text=text, disable_web_page_preview=True, **destination)
