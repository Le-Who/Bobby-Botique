"""
Repository for custom user roles CRUD operations.
"""

from typing import Any

from app import database as db
from app.utils.json_compat import json


async def get_user_custom_roles(user_id: int) -> list[dict[str, Any]]:
    """Returns all custom roles for a user, newest first."""
    return await db.db_query(
        "SELECT id, title FROM user_roles WHERE user_id = $1 ORDER BY created_at DESC",
        (user_id,),
    )


async def get_user_custom_roles_full(user_id: int) -> list[dict[str, Any]]:
    """Returns all custom roles with prompts for a user."""
    return await db.db_query(
        "SELECT id, title, prompt FROM user_roles WHERE user_id = $1 ORDER BY created_at DESC",
        (user_id,),
    )


ROLE_PAGE_SIZE = 6


async def read_role_menu(
    user_id: int, view: str, page: int, detail_id: int | None, *, use_chat: bool, prompt: str | None
) -> dict[str, Any]:
    rows = await db.db_query_for_owner(
        user_id,
        """WITH pref AS (
               SELECT CASE WHEN $2 THEN (
                   SELECT c.system_prompt FROM public.users u JOIN public.chats c USING(user_id)
                   WHERE u.user_id = $1 AND c.token_count IS NOT NULL
               ) ELSE $3::text END AS prompt
           ), tally AS (
               SELECT CASE WHEN $4 IN ('hub', 'my_roles') THEN (
                   SELECT COUNT(*) FROM user_roles WHERE user_id = $1
               ) ELSE 0 END AS n
           )
           SELECT jsonb_build_object(
               'prompt', pref.prompt, 'total', tally.n,
               'active', CASE WHEN pref.prompt <> '' THEN (
                   SELECT jsonb_build_array(id, title) FROM user_roles WHERE user_id = $1 AND prompt = pref.prompt
                   ORDER BY created_at DESC, id DESC LIMIT 1
               ) END,
               'page', CASE WHEN $4 = 'my_roles' THEN (
                   SELECT jsonb_agg(jsonb_build_array(r.id, r.title) ORDER BY r.created_at DESC, r.id DESC) FROM (
                       SELECT id, title, created_at FROM user_roles WHERE user_id = $1 ORDER BY created_at DESC, id DESC
                       LIMIT $6 OFFSET LEAST($5::bigint, GREATEST(tally.n - 1, 0) / $6) * $6
                   ) r
               ) END,
               'detail', CASE WHEN $7::bigint IS NOT NULL THEN (
                   SELECT jsonb_build_object('id', id, 'title', title, 'prompt', LEFT(prompt, 151), 'is_custom', true)
                   FROM user_roles WHERE user_id = $1 AND id = $7
               ) END
           ) AS snapshot FROM pref, tally""",
        (user_id, use_chat, prompt, view, max(0, min(page, 2**31 - 1)), ROLE_PAGE_SIZE, detail_id),
    )
    data = rows[0]["snapshot"]
    return json.loads(data) if isinstance(data, str) else data


async def get_custom_role_count(user_id: int) -> int:
    """Returns number of custom roles for a user."""
    result = await db.db_query("SELECT COUNT(*) as count FROM user_roles WHERE user_id = $1", (user_id,))
    return result[0]["count"] if result else 0


async def get_custom_role_prompt(role_id: int, user_id: int) -> str | None:
    """Returns the prompt for a specific custom role, or None if not found."""
    result = await db.db_query(
        "SELECT prompt FROM user_roles WHERE id = $1 AND user_id = $2",
        (role_id, user_id),
    )
    return result[0]["prompt"] if result else None


async def create_custom_role(user_id: int, title: str, prompt: str) -> None:
    """Creates a new custom role for a user."""
    await db.db_query(
        "INSERT INTO user_roles (user_id, title, prompt) VALUES ($1, $2, $3)",
        (user_id, title, prompt),
    )


async def delete_custom_role(role_id: int, user_id: int) -> None:
    """Deletes a custom role by ID (scoped to user_id for security)."""
    await db.db_query("DELETE FROM user_roles WHERE id = $1 AND user_id = $2", (role_id, user_id))


async def rename_custom_role(role_id: int, user_id: int, new_title: str) -> bool:
    """Return whether the caller's existing role accepted the new title."""
    rows = await db.db_query(
        "UPDATE user_roles SET title = $1 WHERE id = $2 AND user_id = $3 RETURNING id",
        (new_title, role_id, user_id),
    )
    return bool(rows)


async def update_custom_role_prompt(role_id: int, user_id: int, new_prompt: str) -> bool:
    """Updates the prompt of a custom role. Returns True if updated."""
    result = await db.db_query(
        "UPDATE user_roles SET prompt = $1 WHERE id = $2 AND user_id = $3 RETURNING id",
        (new_prompt, role_id, user_id),
    )
    return bool(result)
