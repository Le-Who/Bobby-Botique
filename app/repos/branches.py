"""Conversation branching — fork and restore chat state snapshots.

Provides a lightweight branching mechanism: users can fork the current
conversation into a temporary "what-if" branch, then return to the main
thread. Under the hood, this snapshots ``chat_state.history`` into the
``conversation_branches`` table and restores on demand.
"""

from __future__ import annotations

import json as std_json
import logging
from contextlib import asynccontextmanager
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
from app.repos.chats import _default_model, _extract_message_content
from app.repos.users import is_admin
from app.utils.json_compat import json as db_json

logger = logging.getLogger(__name__)


ForkResult = Literal["created", "already", "missing", "changed", "unconfirmed"]


ReturnResult = Literal["restored", "main", "missing", "changed", "invalid", "unconfirmed"]


class _BranchChanged(Exception):
    """The original chat disappeared or was replaced; undo any tentative branch."""


class _InvalidArchive(Exception):
    """Roll back the archive removal rather than replace a conversation with damaged data."""


@asynccontextmanager
async def _owner_transaction(user_id: int):
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        yield conn
        await clear_user_context(conn=conn, raise_on_error=True)


async def fork_current_chat(user_id: int) -> ForkResult:
    """Archive the active sequence and select its branch in a single owner transaction."""
    try:
        async with _owner_transaction(user_id) as conn:
            outcome = await _fork(conn, user_id)
    except _BranchChanged:
        return "changed"
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logger.warning("Could not confirm conversation fork: %s", type(exc).__name__)
        return "unconfirmed"
    return outcome


async def _branch_origin(conn, user_id: int, admin: bool):
    return await conn.fetchrow(
        """SELECT c.memory_epoch, CASE WHEN c.token_count IS NOT NULL THEN c.branch_id END AS branch_id,
                  CASE WHEN c.user_id IS NULL THEN u.xmin::text END AS first_owner
           FROM public.users u LEFT JOIN public.chats c USING(user_id) WHERE u.user_id=$1
           AND (u.is_authorized=1 OR $2::boolean) AND NOT COALESCE(c.private_data_blocked,false)""",
        user_id,
        admin,
    )


async def _fork(conn, user_id: int) -> ForkResult:
    admin = is_admin(user_id)
    origin = await _branch_origin(conn, user_id, admin)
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
            raise _BranchChanged
        visible_history = False
    else:
        row = await conn.fetchrow(
            """SELECT token_count IS NULL AS legacy,branch_id FROM public.chats
               WHERE user_id=$1 AND memory_epoch=$2 AND NOT private_data_blocked FOR UPDATE""",
            user_id,
            origin["memory_epoch"],
        )
        if row is None:
            raise _BranchChanged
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
        raise _BranchChanged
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
        raise _BranchChanged
    return "created"


async def return_to_main(user_id: int) -> ReturnResult:
    """Replace only the observed branch's active sequence and retire its archive together."""
    try:
        async with _owner_transaction(user_id) as conn:
            result = await _return_to_main(conn, user_id)
    except _InvalidArchive:
        return "invalid"
    except _BranchChanged, asyncpg.IntegrityConstraintViolationError:
        return "changed"
    except (DatabaseError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        logger.warning("Could not confirm conversation return: %s", type(exc).__name__)
        return "unconfirmed"
    return result


async def _return_to_main(conn, user_id: int) -> ReturnResult:
    admin = is_admin(user_id)
    origin = await _branch_origin(conn, user_id, admin)
    if origin is None:
        return "missing"
    if not (branch := origin["branch_id"]):
        return "main"
    epoch = origin["memory_epoch"]
    await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
    if not await conn.fetchval(
        """SELECT true FROM public.chats c JOIN public.users u USING(user_id)
           WHERE c.user_id=$1 AND c.branch_id=$2 AND c.memory_epoch=$3 AND c.token_count IS NOT NULL
             AND NOT c.private_data_blocked AND (u.is_authorized=1 OR $4::boolean)
           FOR UPDATE OF c FOR SHARE OF u""",
        user_id,
        branch,
        epoch,
        admin,
    ):
        return "changed"
    archived = await conn.fetchrow(
        """DELETE FROM public.conversation_branches WHERE user_id=$1 AND id=$2
           RETURNING jsonb_typeof(snapshot_history) AS kind,snapshot_history #>> '{}' AS payload""",
        user_id,
        branch,
    )
    if archived is None:
        raise _BranchChanged
    roles: list[str] = []
    contents: list[str] = []
    try:
        if archived["kind"] not in ("array", "string"):
            raise _InvalidArchive
        history = (db_json.loads if archived["kind"] == "array" else std_json.loads)(archived["payload"])
        if not isinstance(history, list):
            raise _InvalidArchive
        for message in history:
            if not isinstance(message, dict) or not isinstance(role := message.get("role", "user"), str):
                raise _InvalidArchive
            roles.append(role)
            contents.append(_extract_message_content(message))
    except (ValueError, TypeError, RecursionError) as exc:
        raise _InvalidArchive from exc
    await conn.execute("DELETE FROM public.active_chat_messages WHERE user_id=$1", user_id)
    if not await conn.fetchval(
        """SELECT branch_id IS NULL AND NOT EXISTS (SELECT FROM public.active_chat_messages WHERE user_id=$1)
           FROM public.chats WHERE user_id=$1 AND memory_epoch=$2""",
        user_id,
        epoch,
    ):
        raise _BranchChanged
    copied = await conn.fetchval(
        """WITH restored AS (
             INSERT INTO public.active_chat_messages(user_id,role,content)
             SELECT $1,role,content FROM unnest($2::text[],$3::text[]) WITH ORDINALITY AS item(role,content,n)
             ORDER BY n RETURNING 1
           ) SELECT count(*) FROM restored""",
        user_id,
        roles,
        contents,
    )
    if copied != len(roles):
        raise _BranchChanged
    return "restored"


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
                history = std_json.loads(history)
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
