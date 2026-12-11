"""Presentation settings for one confirmed private photo search; there is no history to rewrite."""

from dataclasses import dataclass

from app.database import clear_user_context, db_manager, db_query, reconnect_database, set_user_context
from app.repos.chats import _default_model
from app.repos.users import is_admin


@dataclass(frozen=True, slots=True)
class PhotoQuickSearchInput:
    owner_id: int
    memory_epoch: int
    branch_id: int | None
    model: str
    system_prompt: str | None
    thinking_level: str | None


async def get_photo_quick_search_input(user_id: int) -> PhotoQuickSearchInput | None:
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user_id)
            rows = await db_query(
                """SELECT c.memory_epoch, c.token_count IS NULL AS legacy, c.branch_id, c.model,
                          c.system_prompt, c.thinking_level
                   FROM public.users u LEFT JOIN public.chats c USING (user_id)
                   WHERE u.user_id=$1 AND (u.is_authorized=1 OR $2::boolean)
                     AND NOT COALESCE(c.private_data_blocked,false) FOR KEY SHARE OF u""",
                (user_id, is_admin(user_id)),
                conn=conn,
            )
            if not rows:
                return None
            row = rows[0]
            epoch = row["memory_epoch"]
            if epoch is None:
                # Do not adopt an existing generation created after observing this account without a chat.
                epoch = await conn.fetchval(
                    """INSERT INTO public.chats(user_id) VALUES($1)
                       ON CONFLICT(user_id) DO NOTHING RETURNING memory_epoch""",
                    user_id,
                )
                if epoch is None:
                    return None
        finally:
            await clear_user_context(conn=conn, raise_on_error=True)
    # Old/missing chats have no visible role, branch, or model override. Epoch zero is still a real generation.
    legacy = row["legacy"]
    return PhotoQuickSearchInput(
        user_id,
        epoch,
        None if legacy else row["branch_id"],
        (None if legacy else row["model"]) or _default_model(),
        None if legacy else row["system_prompt"],
        None if legacy else row["thinking_level"],
    )
