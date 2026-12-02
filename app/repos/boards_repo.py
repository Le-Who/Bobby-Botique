"""
Boards repository — CRUD for Collaborative AI-Notes (inline_boards table).

The table is created by migration 035_create_inline_boards.sql.

Lazy bootstrap: if the table is somehow missing, _ensure_table() creates it
inline so the feature degrades gracefully rather than crashing the bot.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from asyncpg import ForeignKeyViolationError

from app import database as db
from app.utils.json_compat import json

logger = logging.getLogger(__name__)

_TABLE_VERIFIED = False


class BoardCreatorUnavailable(Exception):
    """The creator has no account to own this board."""


_CREATE_DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS inline_boards (
        id                          SERIAL PRIMARY KEY,
        inline_msg_id               TEXT        NOT NULL UNIQUE,
        chat_id                     BIGINT,
        message_id                  BIGINT,
        topic                       TEXT        NOT NULL,
        creator_id                  BIGINT      NOT NULL,
        entries                     JSONB       NOT NULL DEFAULT '[]',
        entries_since_last_synthesis INT         NOT NULL DEFAULT 0,
        last_summary                TEXT        NOT NULL DEFAULT '',
        closed                      BOOLEAN     NOT NULL DEFAULT FALSE,
        created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_inline_boards_inline_msg ON inline_boards (inline_msg_id);",
    "CREATE INDEX IF NOT EXISTS idx_inline_boards_chat_msg   ON inline_boards (chat_id, message_id) WHERE chat_id IS NOT NULL;",
]


async def _ensure_table() -> None:
    global _TABLE_VERIFIED
    if _TABLE_VERIFIED:
        return
    try:
        for stmt in _CREATE_DDL_STATEMENTS:
            await db.db_query(stmt)
        _TABLE_VERIFIED = True
    except Exception as exc:
        logger.warning("boards_repo: failed to bootstrap table: %s", exc)


async def create_board(
    inline_msg_id: str,
    topic: str,
    creator_id: int,
) -> int | None:
    """Insert a new board row. Returns the new board id, or None on error."""
    await _ensure_table()
    try:
        rows = await db.db_query(
            """
            INSERT INTO inline_boards (inline_msg_id, topic, creator_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (inline_msg_id) DO NOTHING
            RETURNING id
            """,
            (inline_msg_id, topic, creator_id),
        )
        return rows[0]["id"] if rows else None
    except Exception as exc:
        if (
            isinstance(exc, ForeignKeyViolationError)
            and getattr(exc, "constraint_name", None) == "inline_boards_creator_fk"
        ):
            raise BoardCreatorUnavailable from None
        logger.error("boards_repo.create_board: %s", exc, exc_info=True)
        return None


async def bind_board_reply(
    *,
    board_id: int,
    creator_id: int,
    chat_id: int,
    message_id: int,
) -> dict[str, Any] | None:
    """Bind the original chat message once and accept subsequent replies at that position."""
    await _ensure_table()
    try:
        rows = await db.db_query(
            """
            UPDATE inline_boards
               SET chat_id = $3,
                   message_id = $4,
                   updated_at = CASE WHEN chat_id IS NULL THEN NOW() ELSE updated_at END
             WHERE id = $1 AND creator_id = $2 AND NOT closed
               AND ((chat_id IS NULL AND message_id IS NULL) OR (chat_id = $3 AND message_id = $4))
            RETURNING *
            """,
            (board_id, creator_id, chat_id, message_id),
        )
        return _decode_board(rows[0]) if rows else None
    except Exception as exc:
        logger.error("boards_repo.bind_board_reply: %s", exc, exc_info=True)
        return None


def _decode_board(record: Any) -> dict[str, Any]:
    board = dict(record)
    if isinstance(board.get("entries"), str):
        board["entries"] = json.loads(board["entries"])
    return board


async def get_board_by_inline_msg(inline_msg_id: str) -> dict[str, Any] | None:
    """Return board row as dict, or None if not found / closed."""
    await _ensure_table()
    try:
        rows = await db.db_query(
            "SELECT * FROM inline_boards WHERE inline_msg_id = $1 AND NOT closed",
            (inline_msg_id,),
        )
        return _decode_board(rows[0]) if rows else None
    except Exception as exc:
        logger.error("boards_repo.get_board_by_inline_msg: %s", exc, exc_info=True)
        return None


async def get_board_by_chat_msg(chat_id: int, message_id: int) -> dict[str, Any] | None:
    """Return board row by its chat position (used in reply routing)."""
    await _ensure_table()
    try:
        rows = await db.db_query(
            """
            SELECT * FROM inline_boards
             WHERE chat_id = $1 AND message_id = $2 AND NOT closed
            """,
            (chat_id, message_id),
        )
        return _decode_board(rows[0]) if rows else None
    except Exception as exc:
        logger.error("boards_repo.get_board_by_chat_msg: %s", exc, exc_info=True)
        return None


async def add_entry(
    board_id: int,
    user_name: str,
    text: str,
    *,
    message_id: int | None = None,
) -> list[dict] | None:
    """Append one distinct reply to the board and increment the new-entries counter.

    Returns the updated entries list, or None if the reply was not appended.
    """
    await _ensure_table()
    entry = {
        "user": user_name,
        "text": text[:1000],
        "ts": time.time(),
    }
    if message_id is not None:
        entry["message_id"] = message_id
    duplicate = [{"message_id": message_id}] if message_id is not None else None
    try:
        rows = await db.db_query(
            """
            UPDATE inline_boards
               SET entries                     = entries || $2::jsonb,
                   entries_since_last_synthesis = entries_since_last_synthesis + 1,
                   updated_at                  = NOW()
             WHERE id = $1 AND NOT closed
               AND ($3::jsonb IS NULL OR NOT (entries @> $3::jsonb))
            RETURNING entries, entries_since_last_synthesis
            """,
            (board_id, [entry], duplicate),
        )
        if not rows:
            return None
        entries = rows[0]["entries"]
        if isinstance(entries, str):
            entries = json.loads(entries)
        return entries
    except Exception as exc:
        logger.error("boards_repo.add_entry board_id=%s: %s", board_id, type(exc).__name__)
        return None


async def get_new_entries_count(board_id: int) -> int:
    """Return how many entries have been added since the last synthesis."""
    try:
        rows = await db.db_query(
            "SELECT entries_since_last_synthesis FROM inline_boards WHERE id = $1",
            (board_id,),
        )
        return rows[0]["entries_since_last_synthesis"] if rows else 0
    except Exception as exc:
        logger.error("boards_repo.get_new_entries_count: %s", exc, exc_info=True)
        return 0


async def update_summary(board_id: int, summary: str, *, expected_entry_count: int | None = None) -> bool:
    """Publish a summary only while its board and entry snapshot remain current."""
    if not summary.strip():
        return False
    await _ensure_table()
    try:
        rows = await db.db_query(
            """
            UPDATE inline_boards
               SET last_summary                 = $2,
                   entries_since_last_synthesis = 0,
                   updated_at                   = NOW()
             WHERE id = $1 AND NOT closed
               AND ($3::int IS NULL OR jsonb_array_length(entries) = $3)
            RETURNING id
            """,
            (board_id, summary, expected_entry_count),
        )
        return bool(rows)
    except Exception as exc:
        logger.error("boards_repo.update_summary board_id=%s: %s", board_id, exc, exc_info=True)
        return False


async def close_board(board_id: int) -> bool:
    """Mark the board as closed (no further edits accepted)."""
    await _ensure_table()
    try:
        await db.db_query(
            "UPDATE inline_boards SET closed = TRUE, updated_at = NOW() WHERE id = $1",
            (board_id,),
        )
        return True
    except Exception as exc:
        logger.error("boards_repo.close_board board_id=%s: %s", board_id, exc, exc_info=True)
        return False


async def get_active_boards_count() -> int:
    """Return the number of non-closed boards (monitoring/health check)."""
    try:
        rows = await db.db_query("SELECT COUNT(*) AS cnt FROM inline_boards WHERE NOT closed")
        return rows[0]["cnt"] if rows else 0
    except Exception as exc:
        logger.error("boards_repo.get_active_boards_count: %s", exc, exc_info=True)
        return 0
