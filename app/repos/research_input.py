"""The recent provider input and independent append boundary of a single explicit private research request."""

from dataclasses import dataclass

from app.core.research_budget import RESEARCH_HISTORY_WINDOW
from app.database import clear_user_context, db_manager, db_query, reconnect_database, set_user_context
from app.repos.chats import _default_model
from app.utils.logging_config import timed_operation


@dataclass(frozen=True, slots=True)
class DirectResearchInput:
    owner_id: int
    observed_epoch: int | None
    first_owner: str | None
    branch_id: int | None
    _history_tail_id: int | None
    _legacy_chat_origin: bool
    _default_model_pending: bool
    recent: list[dict]
    model: str
    thinking_level: str | None
    voice_id: str | None
    tts_temperature: float | None
    ltm_enabled: bool
    is_deep_dive: bool
    deep_dive_thread_id: str | None


_RESEARCH_INPUT = """
SELECT u.user_id, u.is_deep_dive, u.deep_dive_thread_id, c.memory_epoch, c.branch_id,
       CASE WHEN c.user_id IS NULL THEN u.xmin::text END AS first_owner,
       c.token_count IS NULL AS legacy, c.model, c.thinking_level, c.voice_id, c.tts_temperature,
       c.ltm_enabled, h.tail_id, h.messages
FROM public.users u LEFT JOIN public.chats c USING (user_id)
LEFT JOIN LATERAL (
    SELECT max(recent.id) AS tail_id,
           array_agg(ARRAY[body.role,body.content] ORDER BY recent.id)
               FILTER (WHERE c.token_count IS NOT NULL) AS messages
    FROM (
        SELECT owned.id FROM (
            SELECT id FROM public.active_chat_messages WHERE user_id=u.user_id OFFSET 0
        ) owned ORDER BY owned.id DESC LIMIT $2
    ) recent
    LEFT JOIN LATERAL (
        SELECT role,content FROM public.active_chat_messages
        WHERE id=recent.id AND c.token_count IS NOT NULL OFFSET 0
    ) body ON true
) h ON true
WHERE u.user_id=$1
"""


@timed_operation("get_direct_research_input")
async def get_direct_research_input(user_id: int) -> DirectResearchInput | None:
    if not db_manager.is_connected:
        await reconnect_database()
    async with db_manager.pool.acquire() as conn, conn.transaction():
        await set_user_context(user_id, False, conn=conn)
        try:
            rows = await db_query(_RESEARCH_INPUT, (user_id, RESEARCH_HISTORY_WINDOW), conn=conn)
            if not rows:
                return None
            row = rows[0]
            legacy = row["legacy"]
            model = None if legacy else row["model"]
            return DirectResearchInput(
                owner_id=row["user_id"],
                observed_epoch=row["memory_epoch"],
                first_owner=row["first_owner"],
                branch_id=row["branch_id"],
                _history_tail_id=row["tail_id"],
                _legacy_chat_origin=legacy,
                _default_model_pending=not model,
                recent=[{"role": role, "parts": [content]} for role, content in row["messages"] or ()],
                model=model or _default_model(),
                thinking_level=None if legacy else row["thinking_level"],
                voice_id=None if legacy else row["voice_id"],
                tts_temperature=None if legacy else row["tts_temperature"],
                ltm_enabled=True if legacy else bool(row["ltm_enabled"]),
                is_deep_dive=bool(row["is_deep_dive"]),
                deep_dive_thread_id=row["deep_dive_thread_id"],
            )
        finally:
            await clear_user_context(conn=conn)
