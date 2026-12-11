"""One Telegram write deadline shared by stages and delivery for one request."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

import httpx
from telegram.error import BadRequest, ChatMigrated, Conflict, Forbidden, InvalidToken, NetworkError, RetryAfter


def write_was_rejected(error: Exception) -> bool:
    """An explicit Bot API refusal or a pinned PTB/HTTPX failure before any request was sent."""
    if isinstance(error, (BadRequest, ChatMigrated, Conflict, Forbidden, InvalidToken, RetryAfter)):
        return True
    return isinstance(error, NetworkError) and isinstance(
        error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    )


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
