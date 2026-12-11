"""Conversation branching — fork and restore chat state snapshots.

Provides a lightweight branching mechanism: users can fork the current
conversation into a temporary "what-if" branch, then return to the main
thread. Under the hood, this snapshots ``chat_state.history`` into the
``conversation_branches`` table and restores on demand.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

import asyncpg

from app.database import (
    clear_user_context,
    db_manager,
    db_query,
    db_query_for_owner,
    reconnect_database,
    set_user_context,
)
from app.errors import DatabaseError
from app.repos.chats import _default_model
from app.repos.users import is_admin

logger = logging.getLogger(__name__)


ForkResult = Literal["created", "already", "missing", "changed", "unconfirmed"]


class _ForkChanged(Exception):
    """The original chat disappeared or was replaced; undo any tentative branch."""


async def fork_current_chat(user_id: int) -> ForkResult:
    """Archive the active sequence and select its branch in a single owner transaction."""
    try:
        if not db_manager.is_connected:
            await reconnect_database()
        async with db_manager.pool.acquire() as conn, conn.transaction():
            await set_user_context(user_id, False, conn=conn)
            outcome = await _fork(conn, user_id)
            await clear_user_context(conn=conn, raise_on_error=True)
    except _ForkChanged:
        return "changed"
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logger.warning("Could not confirm conversation fork: %s", type(exc).__name__)
        return "unconfirmed"
    return outcome


async def _fork(conn, user_id: int) -> ForkResult:
    admin = is_admin(user_id)
    origin = await conn.fetchrow(
        """SELECT c.memory_epoch, CASE WHEN c.token_count IS NOT NULL THEN c.branch_id END AS branch_id,
                  CASE WHEN c.user_id IS NULL THEN u.xmin::text END AS first_owner
           FROM public.users u LEFT JOIN public.chats c USING(user_id) WHERE u.user_id=$1
           AND (u.is_authorized=1 OR $2::boolean) AND NOT COALESCE(c.private_data_blocked,false)""",
        user_id,
        admin,
    )
    if origin is None:
        return "missing"
    if origin["branch_id"]:
        return "already"
    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
    if origin["memory_epoch"] is None:
        if not await conn.fetchval(
            """INSERT INTO public.chats(user_id,model,token_count)
               SELECT user_id,$2,0 FROM public.users WHERE user_id=$1 AND xmin::text=$3
               ON CONFLICT (user_id) DO NOTHING RETURNING true""",
            user_id,
            _default_model(),
            origin["first_owner"],
        ):
            raise _ForkChanged
        visible_history = False
    else:
        row = await conn.fetchrow(
            """SELECT token_count IS NULL AS legacy,branch_id FROM public.chats
               WHERE user_id=$1 AND memory_epoch=$2 AND NOT private_data_blocked FOR UPDATE""",
            user_id,
            origin["memory_epoch"],
        )
        if row is None:
            raise _ForkChanged
        visible_history = not row["legacy"]
        if visible_history and row["branch_id"]:
            return "already"
        if not visible_history:
            await conn.execute(
                """UPDATE public.chats SET token_count=0,model=$2,search_enabled=false,system_prompt=NULL,
                          context_summary=NULL,thinking_level=NULL,temperature=NULL,voice_id=NULL,tts_temperature=NULL
                   WHERE user_id=$1""",
                user_id,
                _default_model(),
            )
    if not await conn.fetchval(
        """SELECT true FROM public.users WHERE user_id=$1 AND (is_authorized=1 OR $2::boolean)
           AND ($3::text IS NULL OR xmin::text=$3) FOR NO KEY UPDATE""",
        user_id,
        admin,
        origin["first_owner"],
    ):
        raise _ForkChanged
    saved = await conn.fetchval(
        """WITH snapshot AS (
               INSERT INTO public.conversation_branches(user_id,label,snapshot_history)
               SELECT $1,'whatif',COALESCE(
                   jsonb_agg(jsonb_build_object('role',role,'parts',jsonb_build_array(content)) ORDER BY id),
                   '[]'::jsonb
               ) FROM public.active_chat_messages WHERE user_id=$1 AND $2::boolean
               RETURNING id
           )
           UPDATE public.chats SET branch_id=snapshot.id FROM snapshot WHERE user_id=$1 RETURNING true""",
        user_id,
        visible_history,
    )
    if not saved:
        raise _ForkChanged
    return "created"


async def restore_branch(user_id: int, branch_id: int) -> list[dict[str, Any]] | None:
    """Restore history from a branch snapshot.

    Returns the snapshot history list or None if not found.
    """
    try:
        result = await db_query_for_owner(
            user_id,
            "SELECT snapshot_history FROM conversation_branches WHERE id = $1 AND user_id = $2",
            (branch_id, user_id),
        )
        if result:
            history = result[0]["snapshot_history"]
            if isinstance(history, str):
                import json as _json

                history = _json.loads(history)
            logger.info("Branch restored: user=%s branch_id=%d msgs=%d", user_id, branch_id, len(history))
            return history
        return None
    except Exception as e:
        logger.error("Failed to restore branch %d for user %s: %s", branch_id, user_id, e)
        return None


async def get_active_branch(user_id: int) -> dict[str, Any] | None:
    """Get the most recent branch for a user (if any)."""
    result = await db_query(
        """SELECT id, label, created_at
           FROM conversation_branches
           WHERE user_id = $1
           ORDER BY created_at DESC
           LIMIT 1""",
        (user_id,),
    )
    return dict(result[0]) if result else None


async def delete_branch(branch_id: int, user_id: int) -> bool:
    """Delete a branch after it's been restored."""
    try:
        await db_query_for_owner(
            user_id,
            "DELETE FROM conversation_branches WHERE id = $1 AND user_id = $2",
            (branch_id, user_id),
        )
        return True
    except Exception:
        return False
