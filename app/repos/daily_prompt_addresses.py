from datetime import date
from enum import Enum
from typing import Any

from app import database as db


class PromptAddresses(Enum):
    SPRINT = "public.daily_2048_prompt_messages"
    TRIVIA = "public.daily_trivia_prompt_messages"
    CROCODILE = "public.crocodile_daily_prompt_messages"

    def __init__(self, table: str) -> None:
        timed = table != "public.crocodile_daily_prompt_messages"
        stamp = ",\n            updated_at = NOW()" if timed else ""
        order = "\n        ORDER BY updated_at DESC, id DESC\n        LIMIT 1" if timed else ""
        register_width = 0 if table == "public.daily_2048_prompt_messages" else 10
        deactivate_width = 10 if table == "public.daily_trivia_prompt_messages" else 0
        self._register = f"""
        INSERT INTO {table} (user_id, puzzle_date, chat_id, message_id)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (user_id, puzzle_date) DO UPDATE SET
            {"chat_id":<{register_width}} = EXCLUDED.chat_id,
            message_id = EXCLUDED.message_id,
            {"is_active":<{register_width}} = TRUE{stamp}
        """
        self._active = f"""
        SELECT id, user_id, puzzle_date, chat_id, message_id
        FROM {table}
        WHERE user_id = $1 AND puzzle_date = $2 AND is_active = TRUE{order}
        """
        self._deactivate = f"""
        UPDATE {table}
        SET {"is_active":<{deactivate_width}} = FALSE{stamp}
        WHERE user_id = $1 AND puzzle_date = $2
        """

    async def register(self, *, user_id: int, puzzle_date: date, chat_id: int, message_id: int) -> None:
        await db.db_query(self._register, (user_id, puzzle_date, chat_id, message_id))

    async def get_active(self, user_id: int, puzzle_date: date) -> dict[str, Any] | None:
        rows = await db.db_query(self._active, (user_id, puzzle_date))
        return rows[0] if rows else None

    async def deactivate(self, user_id: int, puzzle_date: date) -> None:
        await db.db_query(self._deactivate, (user_id, puzzle_date))
