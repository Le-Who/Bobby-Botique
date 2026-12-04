"""Process-local admission shared by the heavy AI and voice callbacks."""

import asyncio
from collections import deque
from contextlib import suppress

from app.runtime_settings import budgets, store

_RECHECK_SECONDS = 1.0


class HeavyCallbackSlots:
    def __init__(self) -> None:
        self._active = 0
        self._waiting: deque[asyncio.Event] = deque()

    def _wake_first(self) -> None:
        if self._waiting:
            self._waiting[0].set()

    async def __aenter__(self) -> None:
        ready = asyncio.Event()
        self._waiting.append(ready)
        if len(self._waiting) == 1:
            ready.set()
        try:
            await ready.wait()
            while True:
                ready.clear()
                snapshot = await store.get_snapshot()
                limit = budgets.effective("heavy-callbacks", snapshot)["max_concurrent"]
                if self._active < limit:
                    self._active += 1
                    return
                with suppress(TimeoutError):
                    async with asyncio.timeout(_RECHECK_SECONDS):
                        await ready.wait()
        finally:
            first = self._waiting[0] is ready
            self._waiting.remove(ready)
            if first:
                self._wake_first()

    async def __aexit__(self, *_: object) -> None:
        self._active -= 1
        self._wake_first()
