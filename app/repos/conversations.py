"""
Conversation CRUD: save, load, switch, rename, delete conversations.

Also includes role data lookup (system roles + user custom roles).

Extracted from app/database.py to isolate conversation-domain logic.
"""

import logging
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.database import (
    clear_user_context,
    db_execute_many,
    db_manager,
    db_query,
    reconnect_database,
    set_user_context,
)
from app.utils.json_compat import json
from app.utils.logging_config import timed_operation


async def get_role_data(role_key: str, user_id: int, *, conn=None) -> dict[str, Any] | None:
    """
    Получает data roles (название, промпт) по keyу.
    Поддерживает системные roles (from prompts.py) и userские (from БД).
    """
    from app.prompt_registry import DEFAULT_ROLES

    if not role_key:
        return None

    if role_key.startswith("user_role:"):
        try:
            role_id = int(role_key.split(":")[1])
            if not -(2**31) <= role_id < 2**31:
                return None
            res = await db_query(
                "SELECT id, title, prompt FROM user_roles WHERE id = $1 AND user_id = $2",
                (role_id, user_id),
                conn=conn,
            )
            if res:
                return {
                    "id": res[0]["id"],
                    "title": res[0]["title"],
                    "prompt": res[0]["prompt"],
                    "is_custom": True,
                    "key": role_key,
                }
        except ValueError, IndexError:
            pass
        except asyncpg.PostgresError:
            if conn is not None:
                raise
    elif role_key in DEFAULT_ROLES:
        meta = DEFAULT_ROLES[role_key]
        return {
            "id": None,
            "title": meta.get("title", role_key),
            "prompt": meta.get("prompt", ""),
            "is_custom": False,
            "key": role_key,
        }

    return None


_TITLE_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    + "".join(chr(c) for c in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000"
)


def _snapshot_title(title: str | None, seed: str | None) -> str:
    from app.repos.analytics import generate_auto_title

    if title is not None:
        return title if len(title) <= 100 else title[:97] + "..."
    text = seed or ""
    if len(text) == 61:
        text = text[:60] + "…"
    return generate_auto_title([{"role": "user", "content": text}])


@asynccontextmanager
async def _owned_chat(user_id, *, isolation=None):
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction(isolation=isolation):
        await set_user_context(user_id, False, conn=conn)
        yield conn
        await clear_user_context(conn=conn, raise_on_error=True)


async def _capture_role(conn, user_id, prompt):
    from app.prompt_registry import DEFAULT_ROLES

    snapshot = {"v": 1, "prompt": prompt, "title": None}
    if not prompt:
        return None, None, snapshot
    composite = None
    for key, entry in DEFAULT_ROLES.items():
        if entry["prompt"] == prompt:
            return None, None, {**snapshot, "key": key, "title": entry["title"]}
        if composite is None and entry["prompt"] and entry["prompt"] in prompt:
            composite = {"key": key, "title": entry["title"]}
    rows = await db_query(
        """SELECT id,title FROM public.user_roles WHERE user_id=$1 AND prompt=$2
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (user_id, prompt),
        conn=conn,
    )
    if rows:
        snapshot["title"] = rows[0]["title"]
        return "user_role", rows[0]["id"], snapshot
    return None, None, {**snapshot, **(composite or {})}


@timed_operation("save_conversation")
async def save_conversation(
    user_id: int, title: str | None, role_type: str | None = None, role_id: int | None = None
) -> int | None:
    try:
        async with _owned_chat(user_id, isolation="repeatable_read") as conn:
            profiles = await db_query(
                """SELECT c.token_count,c.system_prompt,c.private_data_blocked,
                       CASE WHEN $2 AND c.token_count IS NOT NULL THEN (
                           SELECT LEFT(btrim(m.content,$3),61) FROM public.active_chat_messages m
                           WHERE m.user_id=u.user_id AND m.role='user' AND btrim(m.content,$3)<>''
                           ORDER BY m.id LIMIT 1) END AS title_seed
                   FROM public.users u LEFT JOIN LATERAL (
                       SELECT token_count,system_prompt,private_data_blocked FROM public.chats
                       WHERE user_id=u.user_id FOR SHARE) c ON true
                   WHERE u.user_id=$1 FOR KEY SHARE OF u""",
                (user_id, title is None, _TITLE_WHITESPACE),
                conn=conn,
            )
            if not profiles or profiles[0]["private_data_blocked"]:
                return None
            profile = profiles[0]
            persisted = profile["token_count"] is not None
            snapshot = None
            if role_type is None and role_id is None:
                role_type, role_id, snapshot = await _capture_role(
                    conn, user_id, profile["system_prompt"] if persisted else None
                )
            elif role_type in {"role", "user_role"}:
                if role_type == "user_role":
                    match = await db_query(
                        "SELECT id FROM public.user_roles WHERE id=$1 AND user_id=$2", (role_id, user_id), conn=conn
                    )
                else:
                    match = await db_query("SELECT id FROM public.roles WHERE id=$1", (role_id,), conn=conn)
                if not match:
                    return None
            elif role_id is not None:
                return None
            rows = await db_query(
                """INSERT INTO public.conversations (user_id,title,role_type,role_id,token_budget,role_snapshot,summary)
                   VALUES($1,$2,$3,$4,$5,$6::text::jsonb,(SELECT context_summary FROM public.chats
                         WHERE user_id=$1 AND token_count IS NOT NULL)) RETURNING id""",
                (
                    user_id,
                    _snapshot_title(title, profile["title_seed"]),
                    role_type,
                    role_id,
                    profile["token_count"] or 0,
                    json.dumps(snapshot) if snapshot is not None else None,
                ),
                conn=conn,
            )
            if not rows:
                return None
            saved = rows[0]["id"]
            if persisted:
                await db_query("CALL save_chat_to_conversation($1, $2)", (user_id, saved), conn=conn)
            return saved
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        logging.exception("Error in save_conversation")
        return None


async def get_user_conversations(user_id: int, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
    try:
        async with _owned_chat(user_id) as conn:
            result = await db_query(
                """SELECT c.id, c.title, c.role_type, c.role_id, c.summary, c.token_budget, c.created_at,
                          r.title as role_title, COALESCE(ur.title, c.role_snapshot->>'title') as user_role_title
                   FROM public.conversations c
                   LEFT JOIN roles r ON c.role_type = 'role' AND c.role_id = r.id
                   LEFT JOIN user_roles ur ON c.role_type = 'user_role' AND c.role_id = ur.id AND ur.user_id=c.user_id
                   WHERE c.user_id = $1
                   ORDER BY c.created_at DESC
                   LIMIT $2 OFFSET $3""",
                (user_id, limit, offset),
                conn=conn,
            )
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "role_type": row["role_type"],
                "role_id": row["role_id"],
                "summary": row["summary"],
                "token_budget": row["token_budget"],
                "created_at": row["created_at"],
                "role_title": row["role_title"] or row["user_role_title"],
            }
            for row in result
        ]
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return []


async def get_conversation_messages(conversation_id: int, user_id: int, *, conn=None) -> list[dict[str, Any]] | None:
    try:
        query = """
            SELECT cm.role, cm.content, cm.created_at
            FROM public.conversations c
            LEFT JOIN conversation_messages cm ON c.id = cm.conversation_id
            WHERE c.id = $1 AND c.user_id = $2
            ORDER BY cm.created_at ASC, cm.id ASC
        """
        result = await db_query(query, (conversation_id, user_id), conn=conn)

        if not result:
            return None

        if result[0]["role"] is None:
            return []

        return [
            {
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in result
        ]
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return None


@timed_operation("switch_to_conversation")
async def switch_to_conversation(user_id: int, conversation_id: int) -> bool:
    try:
        async with _owned_chat(user_id) as conn:
            query = """
                SELECT c.role_type, c.role_id, c.summary, c.role_snapshot::text AS role_snapshot,
                       current_chat.user_id IS NULL AS needs_chat, COALESCE(r.prompt, ur.prompt) as role_prompt
                FROM public.conversations c
                LEFT JOIN LATERAL (
                    SELECT user_id,private_data_blocked FROM public.chats WHERE user_id=c.user_id FOR UPDATE
                ) current_chat ON true
                LEFT JOIN roles r ON c.role_type = 'role' AND c.role_id = r.id
                LEFT JOIN user_roles ur ON c.role_type = 'user_role' AND c.role_id = ur.id AND ur.user_id=c.user_id
                WHERE c.id = $1 AND c.user_id = $2 AND NOT COALESCE(current_chat.private_data_blocked,false)
            """
            conv_data = await db_query(query, (conversation_id, user_id), conn=conn)

            if not conv_data:
                return False

            role_prompt = conv_data[0]["role_prompt"]
            snapshot = conv_data[0].get("role_snapshot")
            if snapshot is not None:
                snapshot = json.loads(snapshot)
                if (
                    not isinstance(snapshot, dict)
                    or type(snapshot.get("v")) is not int
                    or snapshot["v"] != 1
                    or "prompt" not in snapshot
                    or not isinstance(snapshot["prompt"], str | None)
                ):
                    return False
                if role_prompt is None:
                    role_prompt = snapshot["prompt"]

            if conv_data[0].get("needs_chat") is True:
                from app.repos.chats import _default_model

                await db_query(
                    "INSERT INTO public.chats(user_id,model) VALUES($1,$2) ON CONFLICT(user_id) DO NOTHING",
                    (user_id, _default_model()),
                    conn=conn,
                )
                if not await db_query(
                    "SELECT user_id FROM public.chats WHERE user_id=$1 AND NOT private_data_blocked FOR UPDATE",
                    (user_id,),
                    conn=conn,
                ):
                    return False
            messages = await get_conversation_messages(conversation_id, user_id, conn=conn)
            if messages is None:
                return False

            await db_query(
                "DELETE FROM public.active_chat_messages WHERE user_id = $1",
                (user_id,),
                conn=conn,
            )
            if messages:
                insert_data = [(user_id, msg["role"], str(msg.get("content", ""))) for msg in messages]
                await db_execute_many(
                    "INSERT INTO public.active_chat_messages (user_id, role, content) VALUES ($1, $2, $3)",
                    insert_data,
                    conn=conn,
                )

            if role_prompt is not None or snapshot is not None:
                await db_query(
                    "UPDATE public.chats SET token_count = 0, system_prompt = $1, context_summary = $3 WHERE user_id = $2",
                    (role_prompt, user_id, conv_data[0]["summary"]),
                    conn=conn,
                )
            else:
                await db_query(
                    "UPDATE public.chats SET token_count = 0, context_summary = $2 WHERE user_id = $1",
                    (user_id, conv_data[0]["summary"]),
                    conn=conn,
                )

        return True
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return False


async def rename_conversation(user_id: int, conversation_id: int, new_title: str) -> bool:
    try:
        result = await db_query(
            "UPDATE public.conversations SET title = $1 WHERE id = $2 AND user_id = $3 RETURNING id",
            (new_title, conversation_id, user_id),
        )
        return bool(result)
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return False


async def delete_conversation(user_id: int, conversation_id: int) -> bool:
    try:
        if not db_manager.is_connected:
            await reconnect_database()

        async with db_manager.pool.acquire() as conn, conn.transaction():
            await db_query(
                "DELETE FROM conversation_messages WHERE conversation_id IN "
                "(SELECT id FROM public.conversations WHERE id = $1 AND user_id = $2)",
                (conversation_id, user_id),
                conn=conn,
            )
            result = await db_query(
                "DELETE FROM public.conversations WHERE id = $1 AND user_id = $2 RETURNING id",
                (conversation_id, user_id),
                conn=conn,
            )
            return bool(result)
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return False


async def get_conversation_count(user_id: int) -> int:
    try:
        result = await db_query("SELECT COUNT(*) FROM public.conversations WHERE user_id = $1", (user_id,))
        return result[0]["count"] if result else 0
    except asyncpg.PostgresError, asyncpg.InterfaceError:
        return 0


async def export_user_conversations(user_id: int) -> list[dict[str, Any]]:
    """Return every saved conversation and message for a privacy export.

    Unlike the interactive list helpers, export failures intentionally
    propagate: a successful but incomplete GDPR archive is misleading.
    """
    if not db_manager.is_connected:
        await reconnect_database()

    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            rows = await db_query(
                """
                SELECT
                    conversation.id,
                    conversation.title,
                    conversation.role_type,
                    conversation.role_id,
                    conversation.role_snapshot::text AS role_snapshot,
                    conversation.summary,
                    conversation.token_budget,
                    conversation.created_at,
                    COALESCE(
                        jsonb_agg(
                            jsonb_build_object(
                                'role', message.role,
                                'content', message.content,
                                'created_at', message.created_at
                            )
                            ORDER BY message.created_at ASC, message.id ASC
                        ) FILTER (WHERE message.id IS NOT NULL),
                        '[]'::jsonb
                    ) AS messages
                FROM public.conversations AS conversation
                LEFT JOIN public.conversation_messages AS message
                  ON message.conversation_id = conversation.id
                 AND message.owner_user_id = conversation.user_id
                WHERE conversation.user_id = $1
                GROUP BY
                    conversation.id,
                    conversation.title,
                    conversation.role_type,
                    conversation.role_id,
                    conversation.role_snapshot,
                    conversation.summary,
                    conversation.token_budget,
                    conversation.created_at
                ORDER BY conversation.created_at DESC, conversation.id DESC
                """,
                (user_id,),
                conn=conn,
            )
        finally:
            await clear_user_context(conn=conn)

    exported: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        snapshot = item.get("role_snapshot")
        if isinstance(snapshot, str):
            item["role_snapshot"] = json.loads(snapshot)
        messages = item.get("messages", [])
        if isinstance(messages, str):
            messages = json.loads(messages)
        item["messages"] = messages or []
        exported.append(item)
    return exported
