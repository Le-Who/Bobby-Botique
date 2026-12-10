"""One Telegram write deadline shared by stages and delivery for one request."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from telegram.error import RetryAfter


@dataclass(slots=True)
class TelegramWriteCooldown:
    until: float = 0.0

    @property
    def active(self) -> bool:
        return self.until > time.monotonic()

    def extend(self, hint: float | timedelta, *, now: float) -> None:
        delay = hint.total_seconds() if isinstance(hint, timedelta) else float(hint)
        self.until = max(self.until, now + delay)


async def edit_status(message, text: str, *, cooldown: TelegramWriteCooldown | None = None) -> None:
    if cooldown is not None and cooldown.active:
        return
    try:
        await message.edit_text(text)
    except RetryAfter as error:
        if cooldown is not None:
            cooldown.extend(error.retry_after, now=time.monotonic())
    except Exception as error:
        logging.debug("Telegram status edit skipped: %s", error)
