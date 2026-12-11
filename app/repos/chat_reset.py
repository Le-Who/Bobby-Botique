"""Reset the owner's active topic, not a snapshot of their preferences."""

import logging
from typing import Literal

import asyncpg

from app.database import clear_user_context, db_manager, reconnect_database, set_user_context
from app.errors import DatabaseError
from app.repos.chats import _default_model
from app.repos.users import is_admin

ResearchReset = Literal["keep", "disable_keep_thread", "disable_clear_thread"]


class _TopicChanged(Exception):
    """Roll back, including any tentative first-chat creation."""


async def reset_active_topic(user_id: int, *, research: ResearchReset, keep_prompt: bool = False) -> bool | None:
    """True is committed, False rejected, None unconfirmed. Never replay an uncertain reset."""
    if research not in ("keep", "disable_keep_thread", "disable_clear_thread"):
        raise ValueError("Unknown research reset")
    try:
        if not db_manager.is_connected:
            await reconnect_database()
        async with db_manager.pool.acquire() as conn, conn.transaction():
            await set_user_context(user_id, False, conn=conn)
            await _reset(conn, user_id, research, keep_prompt)
            await clear_user_context(conn=conn, raise_on_error=True)
    except _TopicChanged:
        return False
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logging.warning("Could not confirm active topic reset: %s", type(exc).__name__)
        return None
    return True


async def _reset(conn, user_id: int, research: ResearchReset, keep_prompt: bool) -> None:
    """Pin the first owner or observed generation/branch before waiting; delete after the lock."""
    admin = is_admin(user_id)
    origin = await conn.fetchrow(
        """SELECT c.memory_epoch,c.branch_id,CASE WHEN c.user_id IS NULL THEN u.xmin::text END AS first_owner
           FROM public.users u LEFT JOIN public.chats c USING (user_id) WHERE u.user_id=$1
           AND (u.is_authorized=1 OR $2::boolean) AND NOT COALESCE(c.private_data_blocked,false)""",
        user_id,
        admin,
    )
    if origin is None:
        raise _TopicChanged
    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
    if origin["memory_epoch"] is None:
        created = await conn.fetchval(
            """INSERT INTO public.chats(user_id,model,token_count) SELECT user_id,$2,0 FROM public.users
               WHERE user_id=$1 AND xmin::text=$3 ON CONFLICT(user_id) DO NOTHING RETURNING true""",
            user_id,
            _default_model(),
            origin["first_owner"],
        )
        if not created:
            raise _TopicChanged
        current = None
    else:
        current = await conn.fetchrow(
            """SELECT token_count IS NULL AS legacy,NULLIF(model,'') IS NULL AS missing_model
               FROM public.chats WHERE user_id=$1 AND memory_epoch=$2
               AND branch_id IS NOT DISTINCT FROM $3::integer AND NOT private_data_blocked FOR UPDATE""",
            user_id,
            origin["memory_epoch"],
            origin["branch_id"],
        )
        if current is None:
            raise _TopicChanged
    if not await conn.fetchval(
        """SELECT true FROM public.users WHERE user_id=$1 AND (is_authorized=1 OR $2::boolean)
           AND ($3::text IS NULL OR xmin::text=$3) FOR NO KEY UPDATE""",
        user_id,
        admin,
        origin["first_owner"],
    ):
        raise _TopicChanged
    if current is not None:
        changes = "token_count=0,context_summary=NULL"
        if not keep_prompt or current["legacy"]:
            changes += ",system_prompt=NULL"
        args: list[object] = [user_id]
        if current["legacy"] or current["missing_model"]:
            changes += ",model=$2"
            args.append(_default_model())
        if current["legacy"]:
            changes += ",search_enabled=false,thinking_level=NULL,branch_id=NULL,temperature=NULL,voice_id=NULL,tts_temperature=NULL"
        if not await conn.fetchval(f"UPDATE public.chats SET {changes} WHERE user_id=$1 RETURNING true", *args):
            raise _TopicChanged
    if research != "keep":
        clear = ",deep_dive_thread_id=NULL" if research == "disable_clear_thread" else ""
        if not await conn.fetchval(
            f"UPDATE public.users SET is_deep_dive=false{clear} WHERE user_id=$1 RETURNING true", user_id
        ):
            raise _TopicChanged
    await conn.execute("DELETE FROM public.active_chat_messages WHERE user_id=$1", user_id)
